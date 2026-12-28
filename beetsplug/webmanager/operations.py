"""Operation implementations for the WebManager Beets integration plugin."""

import math
import os
import re
import shutil
import tempfile
import time
import uuid
import logging
import threading
import sys
import unicodedata
import hashlib
import json
from typing import Dict, Any, Optional, List, Tuple
from flask import Blueprint, request, jsonify, g
import beets
from beets import config as beets_config
from beets import util
from .schemas import (
    resolve_safe_descendant,
    is_strict_descendant,
    validate_fields,
    beets_native_fields,
    unsupported_fields,
    ALLOWED_DUPLICATE_ACTIONS,
    DEFAULT_ALLOWED_ROOTS,
    DEFAULT_IMPORT_ROOTS,
)
from .version import PLUGIN_VERSION, PROTOCOL_VERSION
from . import canonical_path, plugin_ops

# Not "beets.webmanager": BeetsPlugin.__init__ creates that name as a beets
# BeetsLogger (str.format, %-style args dropped). A child beets never creates
# stays a stdlib Logger whatever the import order; records still propagate up.
log = logging.getLogger("beets.webmanager.ops")

# Lock to serialize library write operations safely within Beets process
mutation_lock = threading.RLock()

# Async operations registry
_operations: Dict[str, Dict[str, Any]] = {}
_operations_lock = threading.Lock()

DEFAULT_RETENTION_SECONDS = 3600
MAX_COMPLETED_OPERATIONS = 1000

# #300 R3: folder-op outcomes are kept on disk next to the library DB (the
# Beets config dir in the shipped Compose files), so a replayed idempotency
# key still reads its result after a Beets restart. Only final outcomes are
# saved: a step that was running when Beets stopped is not running any more,
# so replaying its key runs it (or refuses it) against the current files.
_DURABLE_TYPES = frozenset({"folder_op", "album_art_set", "album_art_rollback",
                            "album_relocation", "album_relocation_rollback",
                            # #893 review F3; their engine records keep them for good
                            "import_rollback", "import_rollback_undo"})
DURABLE_RETENTION_SECONDS = 7 * 86400
REGISTRY_FILENAME = "webmanager_operations.json"
_FINAL = ("succeeded", "failed")
_durable_file: Optional[str] = None
_IDEMPOTENCY_KEY_RE = re.compile(r"[A-Za-z0-9._:-]{1,200}")

webmanager_bp = Blueprint("webmanager", __name__, url_prefix="/webmanager")


@webmanager_bp.before_request
def _bind_library_music_dir():
    """Beets stores item paths relative to the library directory and
    expands them through a ContextVar that Library() sets only in the
    thread that created it. Werkzeug serves each request on another thread,
    where the var is empty and every item.path loads relative -- so file
    checks, moves and tag writes would act on the wrong path. Bind the
    library's directory for this request's thread. Also loads the durable
    registry on the first request after a restart, so a tag write (a Web
    Manager edit, mbsync) keeps relocation records current (#332)."""
    key = request.headers.get("Idempotency-Key")
    if key is not None and not _IDEMPOTENCY_KEY_RE.fullmatch(key):
        # Keys are saved to disk (#308): a bounded, plain-text key only.
        return jsonify({"error": "Idempotency-Key must be 1-200 characters of A-Z a-z 0-9 . _ : -",
                        "error_code": "INVALID_IDEMPOTENCY_KEY"}), 400
    lib = getattr(g, "lib", None)
    bind_music_dir(lib)
    if lib is not None:
        bind_durable_registry(lib)
    return None


def bind_music_dir(lib) -> None:
    """Bind ``lib``'s directory for the calling thread (a request thread,
    or a background thread an operation starts: threads do not inherit
    the ContextVar)."""
    directory = getattr(lib, "directory", None)
    if not directory:
        return
    try:
        from beets import context as beets_context
    except ImportError:  # Beets before relative path storage: nothing to bind
        return
    beets_context.set_music_dir(directory)


def compute_fingerprint(data: Dict[str, Any]) -> str:
    """Compute stable SHA-256 fingerprint of request payload."""
    try:
        canonical = json.dumps(data, sort_keys=True, default=str)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    except Exception:
        return ""


def _prune_operations_locked():
    """Prune expired completed/failed operations from registry (must hold _operations_lock)."""
    now = time.time()
    to_delete = []
    # Durable outcomes have their own cap, so a burst of ordinary operations
    # can never evict a folder-op or relocation record (#308).
    completed: Dict[bool, List[Tuple[float, str]]] = {True: [], False: []}

    for op_id, op in _operations.items():
        if op.get("status") in _FINAL:
            durable = op.get("type") in _DURABLE_TYPES
            keep = DURABLE_RETENTION_SECONDS if durable else DEFAULT_RETENTION_SECONDS
            if now - op.get("updated_at", now) > keep:
                to_delete.append(op_id)
            else:
                completed[durable].append((op.get("updated_at", 0), op_id))

    for op_id in to_delete:
        del _operations[op_id]

    # Enforce hard upper bound on completed operations, per kind
    for group in completed.values():
        if len(group) > MAX_COMPLETED_OPERATIONS:
            group.sort(key=lambda x: x[0])  # oldest first
            for _, op_id in group[:len(group) - MAX_COMPLETED_OPERATIONS]:
                del _operations[op_id]


def _save_durable_locked() -> None:
    """Write the final durable outcomes atomically (must hold _operations_lock)."""
    if not _durable_file:
        return
    # A reservation token is only meaningful to the live request that holds
    # it: never persist it (P7).
    entries = [{k: v for k, v in op.items() if k != "_token"} for op in _operations.values()
               if op.get("type") in _DURABLE_TYPES and op.get("status") in _FINAL]
    tmp = None
    try:
        # A fresh O_EXCL temp file (mode 0600) never follows a planted
        # symlink; os.replace keeps that mode on the registry (#308).
        fd, tmp = tempfile.mkstemp(prefix=REGISTRY_FILENAME + ".", suffix=".tmp",
                                   dir=os.path.dirname(_durable_file))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(entries, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, _durable_file)
        tmp = None
    except (OSError, ValueError, TypeError) as exc:
        log.warning("webmanager: could not save the operation registry: %s", exc)
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def bind_durable_registry(lib) -> None:
    """Load this library's saved folder-op outcomes, once (#300 R3)."""
    global _durable_file
    db = os.fsdecode(getattr(lib, "path", None) or "")
    path = os.path.join(os.path.dirname(os.path.abspath(db)), REGISTRY_FILENAME) if db and db != ":memory:" else None
    with _operations_lock:
        if path == _durable_file:
            return
        _durable_file = path
        if not path:
            return
        try:
            with open(path, encoding="utf-8") as fh:
                saved = json.load(fh)
        except FileNotFoundError:
            return
        except (OSError, ValueError, RecursionError) as exc:
            log.warning("webmanager: ignoring an unreadable operation registry: %s", exc)
            return
        for op in saved if isinstance(saved, list) else []:
            if not (isinstance(op, dict) and isinstance(op.get("operation_id"), str)
                    and _IDEMPOTENCY_KEY_RE.fullmatch(op["operation_id"])
                    and op.get("type") in _DURABLE_TYPES and op.get("status") in _FINAL):
                continue
            try:
                created, updated = float(op.get("created_at") or 0), float(op.get("updated_at") or 0)
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(created) and math.isfinite(updated)):
                continue  # inf/nan would never be pruned (#308)
            _operations.setdefault(op["operation_id"], {
                "operation_id": op["operation_id"], "type": op["type"], "_fingerprint": op.get("_fingerprint"),
                "status": op["status"], "created_at": created, "updated_at": updated,
                "result": op.get("result"), "error": op.get("error"), "error_code": op.get("error_code"),
            })
        _prune_operations_locked()


def register_operation(
    op_type: str, op_id: Optional[str] = None, fingerprint: Optional[str] = None, create: bool = True
) -> Tuple[str, str]:
    """Register a new operation in the registry with collision check.

    Returns (op_id, status_code) where status_code is 'created', 'exists',
    'collision', or 'absent' (an unknown key when ``create`` is False).
    """
    if not op_id:
        op_id = str(uuid.uuid4())
    with _operations_lock:
        status, _snapshot, _token = _reserve_locked(op_type, op_id, fingerprint, create)
        return op_id, status


def _reserve_locked(op_type: str, op_id: str, fingerprint: Optional[str],
                    create: bool) -> Tuple[str, Optional[Dict[str, Any]], Optional[str]]:
    """Look up ``op_id`` and reserve it if unknown, in one step (must hold
    _operations_lock). Returns (status, a copy of the existing record, the
    new reservation's token). The token lets only this caller forget it
    (#893 review F2)."""
    _prune_operations_locked()
    existing = _operations.get(op_id)
    if existing is not None:
        if fingerprint and existing.get("_fingerprint") and existing.get("_fingerprint") != fingerprint:
            return "collision", None, None
        return "exists", dict(existing), None
    if not create:
        return "absent", None, None
    token = uuid.uuid4().hex
    now = time.time()
    _operations[op_id] = {
        "operation_id": op_id,
        "type": op_type,
        "_fingerprint": fingerprint,
        "_token": token,
        "status": "running",
        "created_at": now,
        "updated_at": now,
        "result": None,
        "error": None,
        "error_code": None,
    }
    return "created", None, token


def forget_operation(op_id: str, token: Optional[str]) -> bool:
    """Drop a reservation that changed nothing, so the same key can run
    again -- only when ``token`` is this caller's own, still-running one."""
    with _operations_lock:
        op = _operations.get(op_id)
        if not token or op is None or op.get("_token") != token or op.get("status") in _FINAL:
            return False
        del _operations[op_id]
        return True


def update_operation(
    op_id: str,
    status: str,
    result: Optional[Dict[str, Any]] = None,
    error: Optional[str] = None,
    error_code: Optional[str] = None,
):
    """Update an operation's status, result, or error."""
    with _operations_lock:
        if op_id in _operations:
            _operations[op_id]["status"] = status
            _operations[op_id]["updated_at"] = time.time()
            if result is not None:
                _operations[op_id]["result"] = result
            if error is not None:
                _operations[op_id]["error"] = error
            if error_code is not None:
                _operations[op_id]["error_code"] = error_code
            if status in _FINAL and _operations[op_id].get("type") in _DURABLE_TYPES:
                _save_durable_locked()


def get_operation(op_id: str) -> Optional[Dict[str, Any]]:
    """Get public operation data by ID, hiding internal fingerprints."""
    with _operations_lock:
        _prune_operations_locked()
        op = _operations.get(op_id)
        if not op:
            return None
        # Return sanitized public copy without _fingerprint
        return {
            "operation_id": op["operation_id"],
            "type": op["type"],
            "status": op["status"],
            "created_at": op["created_at"],
            "updated_at": op["updated_at"],
            "result": op["result"],
            "error": op["error"],
            "error_code": op["error_code"],
        }


_CUSTOM_ALLOWED_ROOTS: Optional[List[str]] = None


def set_allowed_roots(roots: Optional[List[str]]):
    """Explicitly override allowed roots (for testing or runtime override)."""
    global _CUSTOM_ALLOWED_ROOTS
    _CUSTOM_ALLOWED_ROOTS = roots


def get_allowed_roots() -> List[str]:
    """Effective allowed roots for path containment checks.

    Precedence: runtime override > BEETS_ALLOWED_ROOTS env >
    explicit ``webmanager.allowed_roots`` in config.yaml > derived default.
    The derived default is Beets' own library ``directory`` plus the
    configured import roots, so Beets stays the authority over where its
    library lives. DEFAULT_ALLOWED_ROOTS is used only if Beets' directory
    cannot be read at all.
    """
    global _CUSTOM_ALLOWED_ROOTS
    if _CUSTOM_ALLOWED_ROOTS is not None:
        return _CUSTOM_ALLOWED_ROOTS

    env_roots = os.environ.get("BEETS_ALLOWED_ROOTS", "").strip()
    if env_roots:
        return [r.strip() for r in env_roots.split(",") if r.strip()]

    try:
        from beets import config

        if "webmanager" in config and "allowed_roots" in config["webmanager"]:
            roots = config["webmanager"]["allowed_roots"].as_str_seq()
            if roots:
                return list(roots)
    except Exception:
        pass
    return _derived_allowed_roots()


def get_library_directory() -> Optional[str]:
    """Beets' configured library directory, or None when unreadable."""
    try:
        value = beets_config["directory"].as_filename()
    except Exception:
        return None
    if not value or not str(value).strip():
        return None
    return str(value)


def get_library_db_path() -> Optional[str]:
    """Beets' configured library database path, or None when unreadable."""
    try:
        value = beets_config["library"].as_filename()
    except Exception:
        return None
    if not value or not str(value).strip():
        return None
    return str(value)


def _covers_config_dir(directory: str) -> bool:
    """True when ``directory`` is ``/``, the Beets config dir, one of its
    ancestors or one of its descendants (F3i: ``/config/<sub>``). Such a
    directory must not become a mutation root: it would put config.yaml, the
    API key file, the library DB or the provisioned plugin code in scope."""
    config_dirs = ["/config"]
    try:
        config_dirs.append(str(beets_config.config_dir()))
    except Exception:
        pass
    directory = os.path.realpath(str(directory))
    for config_dir in config_dirs:
        real_config_dir = os.path.realpath(config_dir)
        try:
            if os.path.commonpath([directory, real_config_dir]) in (directory, real_config_dir):
                return True
        except ValueError:  # different drives (Windows)
            continue
    return False


_WARNED_DROPPED_ROOTS: set = set()


def _warn_dropped_root(root: str, source: str) -> None:
    # get_allowed_roots() runs per request: warn once per root, not every call.
    if (source, root) in _WARNED_DROPPED_ROOTS:
        return
    _WARNED_DROPPED_ROOTS.add((source, root))
    log.warning(
        "webmanager: not using %s %r as an allowed mutation root (it is /, or contains or is "
        "inside the Beets config directory); set webmanager.allowed_roots explicitly if you "
        "need something else",
        source, root,
    )


def _derived_allowed_roots() -> List[str]:
    directory = get_library_directory()
    if directory and _covers_config_dir(directory):
        _warn_dropped_root(directory, "directory")
        return list(DEFAULT_ALLOWED_ROOTS)
    if not directory:
        return list(DEFAULT_ALLOWED_ROOTS)
    roots: List[str] = []
    for root in [directory] + list(get_import_roots()):
        normalized = os.path.normpath(str(root))
        # An import root of `/` or `/config` would put config.yaml and the
        # API key file in mutation scope too: skip it (S-5).
        if not normalized or normalized in roots:
            continue
        if _covers_config_dir(normalized):
            _warn_dropped_root(normalized, "webmanager.import_roots")
            continue
        roots.append(normalized)
    return roots


_CUSTOM_IMPORT_ROOTS: Optional[List[str]] = None


def set_import_roots(roots: Optional[List[str]]):
    """Explicitly override import roots (for testing or runtime override)."""
    global _CUSTOM_IMPORT_ROOTS
    _CUSTOM_IMPORT_ROOTS = roots


def get_import_roots() -> List[str]:
    """Get configured import roots or defaults.

    Distinct from get_allowed_roots(): import_roots is the narrower set of
    directories a POST /webmanager/import source path may live under. It
    must never fall back to allowed_roots, since allowed_roots also
    includes /music (a Beets-managed destination) and /web-manager-data
    (unrelated app state) -- neither is a valid import intake point.
    """
    global _CUSTOM_IMPORT_ROOTS
    if _CUSTOM_IMPORT_ROOTS is not None:
        return _CUSTOM_IMPORT_ROOTS

    env_roots = os.environ.get("BEETS_WEBMANAGER_IMPORT_ROOTS", "").strip()
    if env_roots:
        return [r.strip() for r in env_roots.split(",") if r.strip()]

    try:
        from beets import config

        if "webmanager" in config and "import_roots" in config["webmanager"]:
            roots = config["webmanager"]["import_roots"].as_str_seq()
            if roots:
                return list(roots)
    except Exception:
        pass
    return DEFAULT_IMPORT_ROOTS


def get_upstream_web_readonly() -> bool:
    """Read Beets' own web.readonly setting, normalized to a safe bool.

    Fails closed (reports readonly=True) on any missing/malformed config
    rather than silently reporting a permissive default -- do not hide an
    unsafe or unexpected upstream configuration state.
    """
    try:
        return bool(beets_config["web"]["readonly"].get(bool))
    except Exception:
        return True


_CORE_CAPABILITIES = ["import", "modify", "remove", "move", "replace_item_file", "quarantine_remove_items", "album_row_merge", "untracked_quarantine", "untracked_attach", "untracked_attach_album", "folder_op", "album_art", "album_art_fetch", "album_row_remove", "import_rollback", "item_path_restore", "album_relocation", "album_relocation_link", "import_duplicate_evidence", "operations", "status", "library_fields", "destination_preview", "singleton_import", "untracked_repoint", "path_settings", "canonical_artist_path"]
_PLUGIN_GATED_CAPABILITIES = ["mbsync", "mbsync_library", "fetchart", "embedart", "lastgenre", "mbsubmit"]


def get_capabilities() -> List[str]:
    """Capabilities this process can actually execute right now.

    Core capabilities (import/modify/remove/move/operations/status) are
    always listed -- they use only Beets' own library API, never a
    third-party plugin. Plugin-gated capabilities (mbsync/fetchart/
    embedart/lastgenre) are listed only when the corresponding Beets
    plugin is genuinely loaded/configured in this process, so Web Manager
    can disable/report those actions cleanly rather than discovering the
    failure only when a user tries to use them.
    """
    caps = list(_CORE_CAPABILITIES)
    for name in _PLUGIN_GATED_CAPABILITIES:
        try:
            if plugin_ops.is_capability_available(name):
                caps.append(name)
        except Exception:
            pass
    return caps


def get_loaded_plugin_names() -> List[str]:
    """Every Beets plugin genuinely loaded in this process right now.

    Distinct from get_capabilities(): capabilities is a curated subset (the
    handful of plugins the webmanager endpoints can drive), this is the
    full list -- used by Web Manager's plugin manifest/health reporting so
    it never has to guess or fall back to a local `import beets` runtime
    check of its own.
    """
    try:
        from beets.plugins import find_plugins
        return sorted({p.name for p in find_plugins() if getattr(p, "name", "")})
    except Exception:
        return []


def _engine_quarantine_root() -> str:
    from .engine_common import _quarantine_root  # at call time: engine_common imports this module lazily
    return _quarantine_root()


@webmanager_bp.route("/status", methods=["GET"])
def get_status():
    """Healthcheck and capability status handshake endpoint."""
    lib_ready = hasattr(g, "lib") and g.lib is not None and hasattr(g.lib, "items")
    return jsonify(
        {
            "protocol_version": PROTOCOL_VERSION,
            "plugin_version": PLUGIN_VERSION,
            "beets_version": getattr(beets, "__version__", "unknown"),
            "capabilities": get_capabilities(),
            "loaded_plugins": get_loaded_plugin_names(),
            "library_ready": lib_ready,
            "upstream_web_readonly": get_upstream_web_readonly(),
            "plugin_mutations_enabled": True,
            # Added in plugin 1.6.0 (protocol 1.0, additive). Older plugins
            # omit these; Web Manager reports them as "unknown".
            "library_directory": get_library_directory(),
            "library_path": get_library_db_path(),
            "allowed_roots": list(get_allowed_roots()),
            "import_roots": list(get_import_roots()),
            "web_include_paths": get_web_include_paths(),
            "fpcalc_available": _binary_available("fpcalc"),
            # Added in plugin 1.30.0 (additive): which fpcalc is in use.
            "fpcalc_path": _binary_path("fpcalc"),
            "ffmpeg_available": _binary_available("ffmpeg"),
            # Added in plugin 1.29.1 (additive): where rollbacks quarantine files.
            "quarantine_root": _engine_quarantine_root(),
            # Added in plugin 1.33.0 (additive): Beets' live `paths:` templates,
            # [query, template] in Beets' order (non-secret; ADR 0008).
            "path_formats": [list(p) for p in g.lib.path_formats] if lib_ready else [],
        }
    )


def get_web_include_paths() -> Optional[bool]:
    """Beets' own web.include_paths, or None when unreadable."""
    try:
        return bool(beets_config["web"]["include_paths"].get(bool))
    except Exception:
        return None


def _binary_available(name: str) -> bool:
    """Whether an executable is on PATH inside the Beets container."""
    return bool(_binary_path(name))


def _binary_path(name: str) -> str:
    """The executable's resolved PATH location, or "" when it is not found."""
    try:
        return shutil.which(name) or ""
    except Exception:
        return ""


@webmanager_bp.route("/operations/<string:op_id>", methods=["GET"])
def get_operation_status(op_id: str):
    """Retrieve status and results of an operation."""
    op = get_operation(op_id)
    if not op:
        return jsonify({"error": "Operation not found", "error_code": "NOT_FOUND"}), 404
    return jsonify(op)


_QUIET_FALLBACKS = ("skip", "asis")
# 2c (#821): matched with re.fullmatch, so a trailing newline (``$`` also
# matches just before a final "\n" under re.match) is rejected outright.
_MB_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


#: An artist or album value that names nothing: placing it would build a
#: path such as "/music/ (0000)/ -  - 01 - Track.mp3" (D3).
_PLACEHOLDER_IDENTITY = re.compile(r"^(\[?unknown( artist| album)?\]?|\[?untitled\]?)?$", re.I)


def blank_identity(value: Any) -> bool:
    return bool(_PLACEHOLDER_IDENTITY.match(str(value or "").strip()))


def album_identity_blank(album) -> bool:
    """D3: moving ``album`` would place it under a blank artist/album."""
    return blank_identity(album.get("album")) or blank_identity(album.get("albumartist"))


def item_identity_blank(item) -> bool:
    if not item.get("album_id"):
        return blank_identity(item.get("artist"))
    return blank_identity(item.get("album")) or (
        blank_identity(item.get("albumartist")) and blank_identity(item.get("artist")))


def _task_identity_blank(task) -> bool:
    """True when an as-is import of ``task`` would place files under an
    empty or placeholder artist/album."""
    items = list(getattr(task, "items", None) or [])
    if not items and getattr(task, "item", None) is not None:
        items = [task.item]
    if not items:
        return False
    if not getattr(task, "is_album", False):  # singleton: Non-Album/$artist/$title
        return any(blank_identity(it.get("artist")) for it in items)
    return any(blank_identity(it.get("album"))
               or (blank_identity(it.get("albumartist")) and blank_identity(it.get("artist")))
               for it in items)  # not yet in the library, so no album_id to go by


def _skip_action():
    try:
        from beets.importer import Action
        return Action.SKIP
    except ImportError:  # older beets
        from beets.importer import action
        return action.SKIP


def _asis_action():
    try:
        from beets.importer import Action
        return Action.ASIS
    except ImportError:  # older beets
        from beets.importer import action
        return action.ASIS


def _refuse_blank_identity(session, task) -> bool:
    if not _task_identity_blank(task):
        return False
    task.webmanager_blank_identity = True
    recorded = getattr(session, "webmanager_tasks", None)
    if recorded is not None and task not in recorded:
        recorded.append(task)
    return True


#: Album ids this request's import added (set only while run_import holds
#: mutation_lock, so concurrent imports elsewhere never count, #344 c).
_IMPORTED_ALBUM_IDS: Optional[List[int]] = None


def on_album_imported(lib, album):
    """``album_imported`` listener: record the album for the running request."""
    if _IMPORTED_ALBUM_IDS is not None:
        _IMPORTED_ALBUM_IDS.append(int(album.id))


def on_import_task_created(session, task):
    """``import_task_created`` listener (D3): without autotag, Beets places an
    album by its own tags, so one with no artist or album name is skipped
    before anything is added or moved. Only Web Manager imports are checked.

    For a Web Manager import it also drops chroma's AcoustID results for the
    task's files: chroma keeps them by path for the life of the process and
    only overwrites them on a successful lookup, so an entry from an earlier
    import of the same path could otherwise vouch for different audio
    (_artist_relaxable G2). chroma fingerprints the task again at
    ``import_task_start``, after this event."""
    if getattr(session, "webmanager_require_identity", False) and _refuse_blank_identity(session, task):
        task.set_choice(_skip_action())
    matches = getattr(sys.modules.get("beetsplug.chroma"), "_matches", None)
    if hasattr(session, "webmanager_tasks") and isinstance(matches, dict):
        for item in getattr(task, "items", None) or []:
            matches.pop(item.path, None)
    return None


#: Penalties that say nothing against a Release pinned by its one search id:
#: the source's tracks the Release lacks are checked as extra items, and
#: ``data_source`` only says the files carry no ``data_source`` of their own
#: (every untagged download does once a second metadata source is loaded).
_PINNED_ALBUM_EXEMPT = frozenset({"missing_tracks", "data_source"})
_PINNED_TRACK_EXEMPT = frozenset({"data_source"})


def _distance_without(dist, album_exempt, track_exempt=_PINNED_TRACK_EXEMPT):
    """(raw, max) of a Beets album Distance with the named album-level
    penalties left out and each track's distance recomputed without the
    named track-level ones. Same weights and sums as Beets' own
    ``Distance.raw_distance``/``max_distance``."""
    weights = dist._weights
    raw = mx = 0.0
    for key, penalties in dist._penalties.items():
        if key in album_exempt or key == "tracks":
            continue
        raw += sum(penalties) * weights[key]
        mx += len(penalties) * weights[key]
    for track_dist in (getattr(dist, "tracks", None) or {}).values():
        t_raw = t_max = 0.0
        for key, penalties in track_dist._penalties.items():
            if key not in track_exempt:
                t_raw += sum(penalties) * weights[key]
                t_max += len(penalties) * weights[key]
        raw += (t_raw / t_max if t_max else 0.0) * weights["tracks"]
        mx += weights["tracks"]
    return raw, mx


#: Separators between the names of a joined artist credit ("A & B", "A feat. B").
_ARTIST_SPLIT = re.compile(r"\s*[,;/&]\s*|\s+(?:x|and|feat\.?|ft\.|featuring|with)\s+")


def _norm_name(name) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(name or "")).casefold().split())


def _artist_parts(name) -> List[str]:
    return [part.strip() for part in _ARTIST_SPLIT.split(_norm_name(name)) if part.strip()]


def _source_artist(task):
    """The source's consensus artist as Beets matched it: ``task.source.artist``
    on Beets 2.14 (no ``cur_artist`` there), ``task.cur_artist`` before."""
    source = getattr(task, "source", None)
    artist = getattr(source, "artist", None) if source is not None else None
    return artist if artist is not None else getattr(task, "cur_artist", None)


def _fp_path_key(path) -> str:
    """Normalize a path (bytes or str) to a stable key for matching the
    backend's per-file fingerprint evidence against a task item's path."""
    if isinstance(path, bytes):
        path = os.fsdecode(path)
    return os.path.normcase(os.path.abspath(path))


def _confirmed_recordings_for_items(task, confirmed) -> Dict[Any, set]:
    """Per task item, the set of recording ids Web Manager's reliable cached
    AcoustID lookup CONFIRMED for that physical file -- resolved by exact path
    key, else by a basename that is unambiguous across the whole task AND
    task-local (under one of ``task.paths``). An item with no such evidence maps
    to an empty set. Only this backend evidence is trusted here; chroma's
    nondeterministic in-session ``_matches`` is never consulted.

    The same task-local/unambiguous-basename rules as the original
    ``_acoustid_hit_every_file`` confirmed branch (#821 2a): the basename
    fallback may borrow only from a task-local evidence entry whose basename is
    unique among both the task items and the evidence, so an unconfirmed sibling
    on an asymmetric multi-disc folder can never borrow a confirming recording.
    """
    items = list(getattr(task, "items", None) or [])
    out: Dict[Any, set] = {it: set() for it in items}
    if not confirmed or not items:
        return out

    def _base(p):
        return os.path.basename(os.fsdecode(p) if isinstance(p, bytes) else p)

    by_key = {_fp_path_key(k): {str(r).lower() for r in (v or [])}
              for k, v in confirmed.items()}
    task_roots = [_fp_path_key(p) for p in (getattr(task, "paths", None) or [])]

    def _task_local(key: str) -> bool:
        if not task_roots:
            return True
        return any(key == r or key.startswith(r + os.sep) for r in task_roots)

    local_conf = {k: v for k, v in confirmed.items() if _task_local(_fp_path_key(k))}
    item_bases = [_base(it.path) for it in items]
    conf_bases = [_base(k) for k in local_conf]
    by_base = {_base(k): {str(r).lower() for r in (v or [])}
               for k, v in local_conf.items()
               if item_bases.count(_base(k)) == 1 and conf_bases.count(_base(k)) == 1}
    for item in items:
        hit = by_key.get(_fp_path_key(item.path))
        if hit is None:
            hit = by_base.get(_base(item.path))
        out[item] = hit or set()
    return out


def _acoustid_hit_every_file(task, match, confirmed=None) -> bool:
    """True when, for every file in the task, AcoustID confirmed the recording
    id of the Release track Beets mapped that file to -- positive
    fingerprint identity evidence for the pinned Release.

    ``confirmed`` is Web Manager's own per-file evidence (plugin 1.23.0),
    ``{path: [recording_id, ...]}``, computed by the backend's reliable cached
    AcoustID lookup at validate/preflight time. When present it is the
    authority. A real ``beet import --search-id`` session does NOT reliably
    populate chroma's in-session module-level ``_matches``: chroma fingerprints
    on ``import_task_start`` via a SEPARATE live AcoustID network lookup
    (chroma.acoustid_match) that is often empty (network/rate-limit/no-result)
    or returns a recording-id shape that does not contain the pinned Release's
    recording for a classical/divergent file -- so the #819 override gated on
    it never fired live. Falling back to chroma's ``_matches`` only when the
    backend supplied nothing keeps the old behaviour for callers that have no
    evidence (the ``track_id`` distance key is 0 even without a hit, so it is
    never the signal). Any file without a confirming recording -> False (fail
    closed)."""
    items = list(getattr(task, "items", None) or [])
    mapping = getattr(match, "mapping", None) or {}
    if not items:
        return False
    if confirmed:
        # Exact path-key, else an unambiguous task-local basename (#821 2a);
        # see _confirmed_recordings_for_items. Every file must carry a confirmed
        # recording that IS its mapped track (fail closed on any that does not).
        by_item = _confirmed_recordings_for_items(task, confirmed)
        for item in items:
            track_id = getattr(mapping.get(item), "track_id", None)
            if not track_id or str(track_id).lower() not in (by_item.get(item) or set()):
                return False
        return True
    chroma = sys.modules.get("beetsplug.chroma")  # imported only when Beets loaded it
    matches = getattr(chroma, "_matches", None)
    if not isinstance(matches, dict):
        return False
    for item in items:
        track_id = getattr(mapping.get(item), "track_id", None)
        hit = matches.get(item.path)
        if not track_id or not hit or track_id not in hit[0]:
            return False
    return True


def _artist_relaxable(task, match, release_id: str, lib, existing_album_id: int, confirmed=None) -> bool:
    """True when the album-level ``artist`` penalty of a missing-track repair
    says nothing against the pinned Release (the source names only some of
    the Release's credited artists, e.g. "38 Spesh" for "38 Spesh & Harry
    Fraud"). Every guard must hold:

    - G1: the library album being repaired is on the pinned Release
      (checked here, not trusted from the caller);
    - G2: chroma is loaded and AcoustID returned, for every file, the
      recording of the Release track Beets mapped it to (chroma's
      ``_matches`` itself, never the ``track_id`` distance key, which is
      also 0 without a hit);
    - G3: every artist name in the source's tags is one of the Release's
      credited artists, and the Release is not Various Artists."""
    if not existing_album_id or lib is None:
        return False
    try:
        album = lib.get_album(int(existing_album_id))
    except Exception:
        return False
    if album is None or album.get("mb_albumid") != release_id:
        return False
    if not _acoustid_hit_every_file(task, match, confirmed):  # G2
        return False
    info = match.info
    if getattr(info, "va", False):
        return False
    parts = _artist_parts(_source_artist(task))
    credits = (getattr(info, "artists", None) or getattr(info, "artists_credit", None)
               or _artist_parts(getattr(info, "artist", None)))
    credits = {_norm_name(name) for name in credits}
    return bool(parts) and all(part in credits for part in parts)


#: Tolerance for the human-confirmed forced-pin TRACKLIST-SANITY rail: a
#: person forcing a legitimate Release has roughly as many files as it has
#: tracks, so the source's file count must not exceed the Release's track
#: count. The structural guard already refuses any extra_item (a source file
#: mapped to no Release track), so a gross over-supply -- e.g. 15 files forced
#: onto a 1-track Release -- never even reaches the forced rung; this is the
#: explicit, mapping-independent re-check of that invariant.
def _forced_pin_tracklist_sane(task, match) -> bool:
    """TRACKLIST-SANITY rail for a human-confirmed forced pin without any
    fingerprint evidence. True only when the source's file count lines up with
    the pinned Release's track count: at least one file and one track, no
    source file left unmapped (``extra_items``), and never more files than the
    Release has tracks. This is what prevents a catastrophic mis-tag -- the one
    guard that still stands once Beets' text-distance ceiling is overridden by
    the human's explicit pick, so it fails closed on any count it cannot
    vouch for."""
    files = len(getattr(task, "items", None) or [])
    mapping = getattr(match, "mapping", None) or {}
    extra_tracks = getattr(match, "extra_tracks", None) or []
    extra_items = getattr(match, "extra_items", None) or []
    # Every Release track is either mapped to a file or missing (extra_tracks).
    tracks = len(mapping) + len(extra_tracks)
    if files <= 0 or tracks <= 0 or extra_items:
        return False
    return files <= tracks


def _fingerprint_disagrees(task, match, confirmed) -> bool:
    """True when Web Manager's reliable cached AcoustID evidence CONFIDENTLY
    identifies some file as a recording OTHER than the pinned track Beets mapped
    it to -- a genuine fingerprint disagreement that must fail closed to review,
    never be forced (#827 tri-state: CONFIRM / DISAGREE / no-proof).

    Only the backend ``confirmed`` evidence is trusted (the same MI-5
    confirmed-only rule the accept path uses). Chroma's in-session ``_matches``
    is NOT consulted: its lookup is a separate, best-effort live AcoustID call
    over a shared, rate-limited public key that returns a recording hit for
    almost ANY catalog file -- a hit that confirms nothing about the pinned
    Release and whose mere presence is nondeterministic (network/rate-limit).
    The previous gate (``_has_any_fingerprint_signal``) treated that presence as
    a blocking "signal", so live -- where chroma IS loaded and fingerprints every
    file at ``import_task_start`` -- the forced pin was blocked for exactly the
    0-confirmed, text-divergent catalog releases it exists to import (#825 live
    failure). CI passed only because its fixture loaded no chroma and blocked
    sockets, so ``_matches`` was always empty.

    A file with no confirmed recording is NOT a disagreement -- it is simply no
    proof, the gap the human's explicit Release pick is allowed to fill. A file
    is a disagreement only when the backend confirmed a recording for it and that
    recording is not the one its mapped track carries."""
    if not confirmed:
        return False
    mapping = getattr(match, "mapping", None) or {}
    by_item = _confirmed_recordings_for_items(task, confirmed)
    for item in (getattr(task, "items", None) or []):
        hit = by_item.get(item) or set()
        track_id = getattr(mapping.get(item), "track_id", None)
        if hit and track_id and str(track_id).lower() not in hit:
            return True
    return False


def _pinned_partial_match(task, release_id: str, allow_missing: bool = True,
                          lib=None, existing_album_id: int = 0, human_confirmed: bool = False,
                          fingerprint_confirmed=None):
    """The Release pinned by the request's one search id as a match, or None.

    Beets caps the recommendation of any match with missing tracks at medium
    (``match.max_rec.missing_tracks``) and counts every missing track in the
    distance, so ``beet import -q --search-id`` always skips a folder of an
    album's missing tracks. A missing-track repair (``allow_missing``) asks
    for exactly that folder, so the missing tracks are not evidence against
    it. With a second metadata source loaded (chroma, deezer), Beets also
    adds its ``data_source`` penalty to the album and to every track of any
    source whose files carry no ``data_source`` -- every download -- which
    alone keeps a perfectly tagged complete album over the strong threshold.
    With exactly one pinned Release that penalty is no evidence either, so it
    is left out for both partial and complete sources.

    Everything else keeps Beets' own bar: the best candidate must be the
    pinned Release, every file must sit on one of its tracks (no extra
    items), no other penalty may be capped below strong, and the distance
    without those penalties must be under ``match.strong_rec_thresh``.

    A missing-track repair may also set the album-level ``artist`` penalty
    aside, only when every guard of ``_artist_relaxable`` holds (repaired
    album on this Release, an AcoustID hit on the mapped recording for every
    file, the source artist a part of the Release's credit). ``album`` and
    every track-level penalty stay in. Such a match is flagged
    ``webmanager_partial_artist_relaxed`` and reported for the audit trail.

    ``human_confirmed`` is the explicit human Confirm/Import-with-ID path (a
    person picked this exact Release after Web Manager verified it); it is
    never set for auto-import or unattended recovery. On that path only, a
    legitimate PARTIAL folder (a subset of the pinned Release's tracks) is let
    past the structural missing-tracks guard even when ``allow_missing`` is
    false, so a full-folder Import-with-ID of, say, 1 of 14 tracks reaches the
    acceptance rungs instead of being rejected outright; ``extra_items`` is
    still always refused. On that path only, and
    only when AcoustID matched every file to the recording of its mapped track
    (``_acoustid_hit_every_file``), complete recording-level fingerprint
    identity accepts the pinned Release irrespective of Beets' text distance:
    fingerprint identity, not text similarity, is the evidence, so classical,
    transliterated and heavy edition/feat. variants import. Every structural
    guard above still holds (pinned Release is best candidate, no extra items,
    no penalty capped below strong), and without a fingerprint hit on every
    file the strong bar is kept (fail closed). Flagged
    ``webmanager_confirmed_fingerprint_primary`` (and, when the text distance
    was also under ``match.medium_rec_thresh``, ``webmanager_confirmed_relaxed``
    for #817 back-compat).

    Finally, on the human-confirmed path only, a FORCED pin accepts the Release
    irrespective of Beets' text distance even WITHOUT any fingerprint evidence:
    the person's explicit Import-with-ID pick of a valid Release IS the identity
    authorization (#813). It is blocked ONLY by a genuine fingerprint
    DISAGREEMENT (``_fingerprint_disagrees``): Web Manager's reliable cached
    AcoustID evidence confidently identified some file as a recording OTHER than
    the pinned track it maps to, so the pinned Release fails closed to review
    rather than being forced -- a human pin fills the gap where there is no proof,
    it never overrides a fingerprint that disagrees. The gate deliberately does
    NOT block on the mere PRESENCE of a fingerprint signal: chroma's in-session
    ``_matches`` returns a hit for almost any catalog file, confirming nothing
    about the pinned Release, and live -- where chroma IS loaded and fingerprints
    every file -- that presence blocked exactly the 0-confirmed, text-divergent
    catalog imports the forced pin exists for (#825 live failure; #827 tri-state).
    The other remaining guard is the TRACKLIST-SANITY rail
    (``_forced_pin_tracklist_sane``): the source's file count must line up with
    the Release's track count, so a gross mismatch (e.g. 15 files onto a 1-track
    Release) is still refused. Every structural guard above still holds (pinned
    Release is best candidate, no extra items, no penalty capped below strong).
    Fingerprint and artist-relaxed acceptance are tried first, so a forced pin
    is only the fall-through for a 0-fingerprint, text-divergent source; it is
    flagged ``webmanager_confirmed_forced`` and reported for the audit trail,
    and never fires on the auto/recovery path (``human_confirmed`` is false
    there). Beets imports with ``write`` on against the pinned Release, so the
    source's messy tags are rewritten with the Release's MusicBrainz metadata as
    a built-in side effect -- the "fix the tags" outcome."""
    candidates = list(getattr(task, "candidates", None) or [])

    def _reject(detail: str):
        # Pure observability (#829, instrument-first): record WHY the pinned
        # match was not accepted so the skip surfaces a specific reason in the
        # operator's job log instead of the generic "no confident match". This
        # only annotates the task and logs; it never changes the return value
        # or any acceptance decision -- every caller still sees None.
        try:
            task.webmanager_pinned_reject_detail = detail
        except Exception:
            pass
        log.info(
            "Pinned release %s not accepted for %s: %s "
            "(candidates=%d, allow_missing=%s, human_confirmed=%s)",
            release_id or "<none>",
            [util.displayable_path(p) for p in getattr(task, "paths", None) or []],
            detail, len(candidates), allow_missing, human_confirmed)
        return None

    if not release_id:
        # Not a pinned import (no search id): normal non-pinned matching runs in
        # super().choose_match. There is no pinned match to reject, so record
        # nothing -- a detail here would mislabel every ordinary autotag skip.
        return None
    if not candidates:
        return _reject("Beets found no candidate for the pinned release "
                       "(the MusicBrainz lookup returned nothing)")
    match = candidates[0]
    best_id = getattr(getattr(match, "info", None), "album_id", None)
    if best_id != release_id:
        return _reject(f"Beets' best candidate was release {best_id or '<unknown>'}, "
                       f"not the pinned release")
    missing = len(getattr(match, "extra_tracks", None) or [])
    extra_items = len(getattr(match, "extra_items", None) or [])
    # ``extra_items`` (a source file mapped to NO Release track) is ALWAYS
    # refused here: forcing it would orphan/mis-tag that file, so a wrong-edition
    # or junk-padded folder stays in review. Missing Release tracks are refused
    # on the automatic path unless a missing-track repair explicitly asked for
    # them (``allow_missing``). On the explicit human-confirmed path a legitimate
    # PARTIAL folder -- a subset of the pinned Release (e.g. 1 of 14 tracks) --
    # is let past this structural guard and the decision deferred to the
    # acceptance rungs below: the base strong rung when the present track(s) match
    # cleanly (``missing_tracks`` is distance-exempt via ``_PINNED_ALBUM_EXEMPT``),
    # else the forced-pin rung, whose ``_forced_pin_tracklist_sane`` rail already
    # encodes the correct partial-album safety rule (files <= tracks AND no
    # ``extra_items``). Without this, a full-folder human Import-with-ID of a
    # subset (``allow_missing`` False, since it is not a staged subset) was
    # rejected outright before the forced rung ever ran -- the owner's "a partial
    # album can't import" defect. The automatic/recovery path (``human_confirmed``
    # false) is byte-for-byte unchanged: the condition still reads
    # ``missing and not allow_missing``.
    if (missing and not allow_missing and not human_confirmed) or extra_items:
        return _reject(
            f"the pinned release tracklist does not line up with the folder: "
            f"{missing} missing release track(s), {extra_items} extra local file(s) "
            f"(allow_missing={allow_missing}, human_confirmed={human_confirmed})")
    dist = match.distance
    keys = set(dist.keys())
    for track_dist in (getattr(dist, "tracks", None) or {}).values():
        keys.update(track_dist.keys())
    max_rec = beets_config["match"]["max_rec"]
    for key in keys - {"missing_tracks"}:  # an explicit data_source cap still holds
        if key in max_rec.keys() and max_rec[key].as_str() != "strong":
            return _reject(f"Beets capped the '{key}' penalty at "
                           f"'{max_rec[key].as_str()}' (below 'strong'), so the pinned "
                           f"match cannot be accepted")
    thresh = beets_config["match"]["strong_rec_thresh"].as_number()
    raw, max_distance = _distance_without(dist, _PINNED_ALBUM_EXEMPT)
    if max_distance > 0 and raw / max_distance < thresh:
        return match
    # Explicit human confirm, fingerprint-backed: complete recording-level
    # fingerprint identity (AcoustID matched every file to the recording of its
    # mapped track) accepts the pinned Release IRRESPECTIVE of Beets' text
    # distance -- the text ceiling is overridden, not merely raised. Fail closed
    # to strong (above) when any file lacks a hit, and never on the
    # auto/recovery path. raw/max is computed only for the log and the #817
    # back-compat sub-flag; it does not gate acceptance.
    if human_confirmed and _acoustid_hit_every_file(task, match, fingerprint_confirmed):
        medium = beets_config["match"]["medium_rec_thresh"].as_number()
        ratio = (raw / max_distance) if max_distance > 0 else 0.0
        task.webmanager_confirmed_fingerprint_primary = True
        if max_distance > 0 and ratio < medium:
            # #817 back-compat: the common sub-case (text also under medium)
            # keeps its telemetry flag.
            task.webmanager_confirmed_relaxed = True
        log.info("Pinned release %s accepted for %s on the explicit human-confirmed "
                 "path by complete recording-level fingerprint identity (AcoustID hit on "
                 "every file); text ceiling overridden (distance %.4f)",
                 release_id,
                 [util.displayable_path(p) for p in getattr(task, "paths", None) or []],
                 ratio)
        return match
    if missing and _artist_relaxable(task, match, release_id, lib, existing_album_id, fingerprint_confirmed):
        raw, max_distance = _distance_without(dist, _PINNED_ALBUM_EXEMPT | {"artist"})
        if max_distance > 0 and raw / max_distance < thresh:
            task.webmanager_partial_artist_relaxed = True
            log.info("Pinned release %s accepted for %s with the artist penalty set aside "
                     "(source artist %r, AcoustID hit on every file)", release_id,
                     [util.displayable_path(p) for p in getattr(task, "paths", None) or []],
                     _source_artist(task))
            return match
    # Explicit human confirm, FORCED pin (no fingerprint DISAGREEMENT): the
    # person picked this exact valid Release via Import-with-ID, which IS the
    # identity authorization (#813). Blocked only by a genuine fingerprint
    # disagreement (_fingerprint_disagrees); the mere presence of chroma's
    # in-session signal no longer blocks it (#825 live / #827). The text ceiling
    # is overridden; the TRACKLIST-SANITY rail is the remaining guard (a gross
    # file/track mismatch is refused). Tried last, so fingerprint/artist-relaxed
    # acceptance (stronger evidence) win the flag first; never on the
    # auto/recovery path (human_confirmed false). Beets' write-on import then
    # rewrites the source's tags with this Release's MusicBrainz metadata.
    if (human_confirmed and not _fingerprint_disagrees(task, match, fingerprint_confirmed)
            and _forced_pin_tracklist_sane(task, match)):
        ratio = (raw / max_distance) if max_distance > 0 else 0.0
        task.webmanager_confirmed_forced = True
        log.warning(
            "Pinned release %s FORCED for %s on the explicit human-confirmed path "
            "with no fingerprint disagreement (the human's Release pick is the identity "
            "authority, #813); tracklist counts line up and no source file is "
            "unmapped; text ceiling overridden (distance %.4f). Beets will tag the "
            "files as this release, correcting the source metadata.",
            release_id,
            [util.displayable_path(p) for p in getattr(task, "paths", None) or []],
            ratio)
        return match
    # Fell through every acceptance rung. Name which guard refused so the skip
    # is diagnosable; the helpers below are read-only, so this changes nothing.
    if not human_confirmed:
        return _reject("text distance is over the strong threshold and there is no "
                       "fingerprint confirmation; the automatic path keeps the strong bar")
    if _fingerprint_disagrees(task, match, fingerprint_confirmed):
        return _reject("human-confirmed forced pin refused: backend AcoustID evidence "
                       "identifies a file as a recording other than its pinned track")
    if not _forced_pin_tracklist_sane(task, match):
        files_n = len(getattr(task, "items", None) or [])
        tracks_n = len(getattr(match, "mapping", None) or {}) + len(getattr(match, "extra_tracks", None) or [])
        extra_n = len(getattr(match, "extra_items", None) or [])
        return _reject(
            "human-confirmed forced pin refused by tracklist sanity: "
            f"files={files_n}, mapped+missing tracks={tracks_n}, extra_items={extra_n}")
    return _reject("pinned match not accepted (no acceptance rung applied)")


_EVIDENCE_MAX_IDS = 200
_EVIDENCE_MAX_DUPLICATES = 10


def _attr(fn):
    try:
        return fn()
    except Exception:
        return None


def _duplicate_entry(obj) -> Dict[str, Any]:
    """One library object Beets' duplicate check matched (an Album, or an Item
    for a singleton import)."""
    is_album = callable(getattr(obj, "items", None))
    items = _attr(lambda: list(obj.items())) if is_album else [obj]
    return {
        "album_id": _attr(lambda: obj.id) if is_album else None,
        "item_id": None if is_album else _attr(lambda: obj.id),
        "mb_releasegroupid": _attr(lambda: obj.get("mb_releasegroupid") or None),
        "mb_albumid": _attr(lambda: obj.get("mb_albumid") or None),
        "item_count": len(items) if items is not None else None,
        "recording_ids": [_attr(lambda it=it: it.get("mb_trackid") or None)
                          for it in (items or [])[:_EVIDENCE_MAX_IDS]],
        "albumartist": _attr(lambda: obj.get("albumartist") or None),
        "album": _attr(lambda: obj.get("album") or None),
        # What Beets stores about each file's audio, so Web Manager can tell
        # a quality upgrade from a plain re-import without reading the files.
        "items_quality": [{k: _attr(lambda it=it, k=k: it.get(k) or None)
                           for k in ("format", "bitrate", "samplerate", "bitdepth")}
                          for it in (items or [])[:_EVIDENCE_MAX_IDS]],
    }


def duplicate_evidence(task, found_duplicates) -> Dict[str, Any]:
    """Identity evidence for a task Beets' (name-only) duplicate check flagged:
    what the task matched and what the matched library albums hold, so Web
    Manager can tell a true re-import from a same-named different release.
    Each field is None when Beets did not provide it (e.g. no match, as-is)."""
    m = getattr(task, "match", None)
    info = getattr(m, "info", None)
    mapping = getattr(m, "mapping", None)  # AlbumMatch only
    return {
        "choice": _attr(lambda: task.choice_flag.name),
        "data_source": _attr(lambda: info.data_source),
        "distance": _attr(lambda: float(m.distance)) if m is not None else None,
        "release_id": _attr(lambda: info.album_id),
        "release_group_id": _attr(lambda: info.releasegroup_id),
        "release_track_count": _attr(lambda: len(info.tracks)),
        "task_item_count": _attr(lambda: len(task.items)),
        "mapped_count": _attr(lambda: len(mapping)),
        "extra_items": _attr(lambda: len(m.extra_items)),
        "extra_tracks": _attr(lambda: len(m.extra_tracks)),
        "recording_ids": _attr(lambda: [ti.track_id for ti in list(mapping.values())[:_EVIDENCE_MAX_IDS]]),
        "duplicates": [_duplicate_entry(d) for d in list(found_duplicates or [])[:_EVIDENCE_MAX_DUPLICATES]],
    }


def _pinned_singleton_match(task, track_id: str, human_confirmed: bool, confirmed):
    """Singleton import (plugin 1.31.0, capability ``singleton_import``): on
    the explicit human-confirmed path only, accept the pinned Recording
    (``beet import -s --search-id``) when Web Manager's own AcoustID lookup
    confirmed exactly that recording for this file, although the file's tags
    are too far from it for Beets' strong bar (an untagged or badly tagged
    file). Never without fingerprint evidence naming the pinned recording,
    never on the automatic path; None leaves Beets' own choice in charge."""
    if not (human_confirmed and track_id and confirmed):
        return None
    item = getattr(task, "item", None)
    if item is None or getattr(task, "is_album", False):
        return None
    track_id = str(track_id).lower()
    key = _fp_path_key(item.path)
    rids = {str(r).lower() for k, v in confirmed.items() if _fp_path_key(k) == key for r in (v or [])}
    if rids != {track_id}:
        return None
    for cand in getattr(task, "candidates", None) or []:
        info = getattr(cand, "info", None)
        if str(getattr(info, "track_id", "") or "").lower() == track_id:
            return cand
    return None


def _import_session_class(autotag: bool, tasks: List[Any], pinned_release_id: str = "",
                          allow_missing_tracks: bool = False, existing_album_id: int = 0,
                          human_confirmed: bool = False, fingerprint_confirmed=None):
    """Beets' own import session: the quiet terminal session (what
    ``beet import -q`` runs) when autotagging, else the base session.

    The returned subclass only records each task Beets decides on, so the
    caller can report the ones Beets skipped (no strong match under
    quiet_fallback=skip, or a duplicate with duplicate_action=skip)."""
    from beets.importer import ImportSession

    base = ImportSession
    if autotag:
        try:  # beets >= 2.4
            from beets.ui.commands.import_.session import TerminalImportSession as base
        except ImportError:  # older beets
            from beets.ui.commands import TerminalImportSession as base

    class _RecordingSession(base):
        webmanager_tasks = tasks
        webmanager_require_identity = not autotag

        def choose_match(self, task):
            tasks.append(task)
            partial = _pinned_partial_match(task, pinned_release_id, allow_missing_tracks,
                                            self.lib, existing_album_id, human_confirmed,
                                            fingerprint_confirmed)
            if partial is not None:
                # Stock choose_match lets plugins act first (badfiles'
                # import_action_on_error: skip); the override must not skip that.
                from beets import plugins
                actions = [a for a in plugins.send("import_task_before_choice", session=self, task=task) if a]
                if len(actions) > 1:
                    raise plugins.PluginConflictError(
                        "Only one handler for `import_task_before_choice` may return an action.")
                if actions:
                    # #444: a honoured before_choice skip is its own reason
                    # (plugin_skip), not the no_strong_match the surviving
                    # candidates would otherwise imply.
                    if actions[0] == _skip_action():
                        task.webmanager_plugin_skip = True
                    return self._identity_checked(task, actions[0])
                task.webmanager_partial_match = bool(partial.extra_tracks)
                return partial
            # Stock path: super().choose_match sends import_task_before_choice
            # itself (exactly once). #444: watch whether a listener vetoes --
            # without sending the event a second time, which would run observer
            # listeners twice -- so a plugin skip here is also labelled
            # plugin_skip rather than no_strong_match.
            from beets.plugins import BeetsPlugin
            _bc = "import_task_before_choice"
            _orig = BeetsPlugin.listeners.get(_bc)
            _acted: List[Any] = []
            if _orig:
                def _watch(fn):
                    def inner(**kw):
                        r = fn(**kw)
                        # Only a TRUTHY return is an action beets honours; it
                        # filters the same way (if action) as the partial path
                        # above (if a). A contract-violating falsey non-None
                        # return is discarded by beets, so it is not a veto and
                        # must not be mislabelled plugin_skip (#444 QA F1).
                        if r:
                            _acted.append(r)
                        return r
                    return inner
                BeetsPlugin.listeners[_bc] = [_watch(fn) for fn in _orig]
            try:
                choice = super().choose_match(task)
            finally:
                if _orig is not None:
                    BeetsPlugin.listeners[_bc] = _orig
            if _acted and choice == _skip_action():
                task.webmanager_plugin_skip = True
            return self._identity_checked(task, choice)

        def choose_item(self, task):
            tasks.append(task)
            pinned = _pinned_singleton_match(task, pinned_release_id, human_confirmed, fingerprint_confirmed)
            if pinned is not None:
                task.webmanager_confirmed_fingerprint_primary = True
                return pinned
            return self._identity_checked(task, super().choose_item(task))

        def _identity_checked(self, task, choice):
            # D3: the as-is fallback keeps the file tags; none may be blank.
            if choice == _asis_action() and _refuse_blank_identity(self, task):
                return _skip_action()
            return choice

        def get_duplicate_action(self, task, found_duplicates):
            task.webmanager_duplicate = True
            try:
                task.webmanager_duplicate_evidence = duplicate_evidence(task, found_duplicates)
            except Exception:  # evidence is advisory; never break Beets' import
                task.webmanager_duplicate_evidence = None
            if task not in tasks:
                tasks.append(task)
            return super().get_duplicate_action(task, found_duplicates)

    return _RecordingSession


# Forced off for every import and restored afterwards. `delete` removes the
# source after a copy (beets importer/tasks.py `if copy and delete`), which
# would destroy seeding torrent files; Web Manager moves only via `move`.
_FORCED_OFF_IMPORT_MODES = ("link", "hardlink", "reflink", "delete")


def _symlink_free_below(path: str, roots: List[str]) -> bool:
    """Whether ``path`` lies lexically inside one of ``roots`` with no symlink
    component below it. A move import must not follow a link out of an
    app-managed folder into, say, a seeding torrent folder. A root that is
    itself a symlink is accepted as configured and as its real path (the
    backend sends resolved paths); only components below it are checked."""
    from . import folder_ops  # it imports this module
    for root in roots:
        for candidate in {os.path.abspath(root), os.path.realpath(root)}:
            try:
                folder_ops.contained_path(path, candidate)
                return True
            except folder_ops._Refused:
                continue
    return False


def _is_link(path: str) -> bool:
    return os.path.islink(path) or os.path.isjunction(path)


def _tree_has_link(path: str) -> bool:
    """Whether ``path`` or anything below it is a symlink or junction. Beets'
    sorted_walk follows symlinked subfolders, so a move import of a folder
    holding ``Disc 1 -> <seeding folder>`` would move the seeding files."""
    if _is_link(path):
        return True
    for top, dirs, files in os.walk(path, followlinks=False):
        if any(_is_link(os.path.join(top, n)) for n in dirs + files):
            return True
    return False


_MOVE_LINK_ERROR = "A move import source must not be or contain a symlink"


class _MoveSourceRefused(Exception):
    """A move import source gained a symlink after the request check."""


@webmanager_bp.route("/import", methods=["POST"])
def run_import():
    """Confirmed non-interactive import execution inside Beets."""
    data = request.get_json(force=True, silent=True) or {}
    paths = data.get("paths", [])
    if isinstance(paths, str):
        paths = [paths]

    if not paths or not isinstance(paths, list):
        return jsonify({"error": "Missing or invalid 'paths' parameter", "error_code": "INVALID_PATHS"}), 400

    # Policy 1: Beets' own quiet importer. With autotag, Beets matches the
    # files itself (beet import -q [--search-id]); quiet_fallback decides what
    # happens to an album without a strong match (skip by default).
    autotag = bool(data.get("autotag", False))
    quiet_fallback = str(data.get("quiet_fallback") or "skip").lower()
    if quiet_fallback == "asis":
        # An unmatched album imported with whatever tags it has gets no
        # verified identity (QA D3, music-identity). Refused, not gated: no
        # operator setting can supply the evidence the match lacked.
        return jsonify({
            "error": "quiet_fallback 'asis' is refused: an album Beets cannot match is left in place for review",
            "error_code": "ASIS_REFUSED",
        }), 400
    if quiet_fallback not in _QUIET_FALLBACKS:
        return jsonify({
            "error": "quiet_fallback must be 'skip' or 'asis'",
            "error_code": "INVALID_QUIET_FALLBACK",
        }), 400
    search_ids = data.get("search_ids") or []
    if (
        not isinstance(search_ids, list)
        or not all(isinstance(x, str) and _MB_UUID.fullmatch(x) for x in search_ids)
        or (search_ids and not autotag)
    ):
        return jsonify({
            "error": "search_ids must be lowercase MusicBrainz Release IDs and need autotag",
            "error_code": "INVALID_SEARCH_IDS",
        }), 400

    # A missing-track repair: accept the pinned Release although the source
    # holds only some of its tracks (_pinned_partial_match).
    allow_missing_tracks = data.get("allow_missing_tracks", False)
    if not isinstance(allow_missing_tracks, bool) or (allow_missing_tracks and len(search_ids) != 1):
        return jsonify({
            "error": "allow_missing_tracks must be a boolean and needs exactly one search_id",
            "error_code": "INVALID_ALLOW_MISSING_TRACKS",
        }), 400
    # The library album a missing-track repair fills (_artist_relaxable G1).
    existing_album_id = data.get("existing_album_id", 0)
    if isinstance(existing_album_id, bool) or not isinstance(existing_album_id, int) or existing_album_id < 0:
        return jsonify({
            "error": "existing_album_id must be a non-negative integer",
            "error_code": "INVALID_EXISTING_ALBUM_ID",
        }), 400

    # The explicit human Confirm/Import-with-ID path (plugin 1.21.0). On this
    # path only, a fingerprint-backed pinned Release may be accepted at the
    # medium rather than the strong bar (_pinned_partial_match). Never set by
    # auto-import or unattended recovery, so their gate is unchanged.
    human_confirmed = data.get("human_confirmed", False)
    if not isinstance(human_confirmed, bool):
        return jsonify({
            "error": "human_confirmed must be a boolean",
            "error_code": "INVALID_HUMAN_CONFIRMED",
        }), 400

    # Web Manager's own per-file fingerprint evidence (plugin 1.23.0):
    # {source_file_path: [recording_id, ...]}, the recording(s) the backend's
    # reliable cached AcoustID lookup confirmed for each file. It is what the
    # human-confirmed fingerprint-primary acceptance (_pinned_partial_match)
    # reads INSTEAD of chroma's in-session _matches, which a pinned
    # --search-id run does not reliably populate. Keys and recording ids are
    # validated; anything malformed is dropped (fail closed -> strong bar).
    raw_fp = data.get("fingerprint_confirmed") or {}
    fingerprint_confirmed: Dict[str, List[str]] = {}
    if isinstance(raw_fp, dict):
        for k, v in raw_fp.items():
            if isinstance(k, str) and k and isinstance(v, list):
                rids = [x.lower() for x in v if isinstance(x, str) and _MB_UUID.fullmatch(x.lower())]
                if rids:
                    fingerprint_confirmed[k] = rids

    # 2b (#821) defense-in-depth: this fingerprint evidence relaxes Beets' text
    # bar ONLY on the explicit human-confirmed path. The backend already sends
    # it only then (test_fingerprint_confirmed_forwarded_only_on_the_human_path),
    # so this is no behaviour change on the real auto/recovery path; it just
    # ensures a crafted authenticated request can never reach _pinned_partial_match
    # / _artist_relaxable with evidence while human_confirmed is false.
    if not human_confirmed:
        fingerprint_confirmed = {}

    # Policy 2: Validate duplicate_action strictly
    raw_dup = data.get("duplicate_action", "skip")
    if raw_dup is not None:
        duplicate_action = str(raw_dup).lower()
        if duplicate_action not in ALLOWED_DUPLICATE_ACTIONS:
            return jsonify({
                "error": f"Invalid duplicate_action '{duplicate_action}'",
                "error_code": "INVALID_DUPLICATE_ACTION",
            }), 400
    else:
        duplicate_action = "skip"

    # Policy 3: Path containment — import source paths must be strict
    # descendants of import_roots (e.g. /downloads), never allowed_roots.
    # import_roots is deliberately narrower: /music (a Beets-managed
    # destination) and /web-manager-data must never be valid import
    # sources just because they are allowed roots for another operation.
    import_roots = get_import_roots()
    copy = bool(data.get("copy", False))
    move = bool(data.get("move", True))
    # In-place import (copy=no, move=no) may also target a folder strictly
    # inside the Beets library directory: the files stay where they are.
    library_dir = get_library_directory() if not copy and not move else None
    if library_dir and _covers_config_dir(library_dir):
        # Same guard as _derived_allowed_roots(): a library directory of `/`
        # or one containing /config must not open the config dir to imports.
        return jsonify({
            "error": "In-place import is not allowed: the Beets library directory contains the config directory",
            "error_code": "PATH_NOT_ALLOWED",
        }), 400
    safe_paths: List[str] = []
    for p in paths:
        if not p or not isinstance(p, str) or "\x00" in p:
            return (
                jsonify(
                    {
                        "error": "Source path must be a strict child of an import root",
                        "error_code": "PATH_NOT_ALLOWED",
                    }
                ),
                400,
            )
        safe_p = resolve_safe_descendant(p, import_roots)
        if safe_p is None and library_dir:
            safe_p = resolve_safe_descendant(p, [library_dir])
        if safe_p is None:
            return (
                jsonify(
                    {
                        "error": "Source path must be a strict child of an import root",
                        "error_code": "PATH_NOT_ALLOWED",
                    }
                ),
                400,
            )
        if move and not _symlink_free_below(p, import_roots):
            return jsonify({
                "error": _MOVE_LINK_ERROR,
                "error_code": "PATH_NOT_ALLOWED",
            }), 400
        safe_paths.append(safe_p)

    write = bool(data.get("write", True))
    incremental = bool(data.get("incremental", False))
    singletons = bool(data.get("singletons", False))
    pretend = bool(data.get("pretend", False))
    raw_set_fields = data.get("set_fields") or {}
    set_fields = validate_fields(raw_set_fields, is_album=False) if isinstance(raw_set_fields, dict) else {}

    is_async = request.headers.get("Prefer") == "respond-async" or data.get("async", False)
    op_id = request.headers.get("Idempotency-Key") or str(uuid.uuid4())
    fingerprint = compute_fingerprint(data)

    reg_id, reg_status = register_operation("import", op_id, fingerprint=fingerprint)
    if reg_status == "collision":
        return (
            jsonify(
                {
                    "error": "Operation ID collision: payload does not match existing operation",
                    "error_code": "OPERATION_COLLISION",
                }
            ),
            409,
        )

    if reg_status == "exists":
        existing = get_operation(op_id)
        if existing:
            if existing["status"] == "running":
                return jsonify({"operation_id": op_id, "status": "running"}), 202
            if existing["status"] == "succeeded":
                return (
                    jsonify(
                        {
                            "operation_id": op_id,
                            "status": "succeeded",
                            "result": existing.get("result"),
                        }
                    ),
                    200,
                )
            if existing["status"] == "failed":
                return (
                    jsonify(
                        {
                            "operation_id": op_id,
                            "status": "failed",
                            "error": existing.get("error"),
                            "error_code": existing.get("error_code", "IMPORT_FAILED"),
                        }
                    ),
                    500,
                )

    # For newly created operations, verify source path existence
    for safe_p in safe_paths:
        if not os.path.exists(safe_p):
            update_operation(op_id, "failed", error="Source path does not exist", error_code="SOURCE_NOT_FOUND")
            return (
                jsonify(
                    {
                        "error": "Source path does not exist",
                        "error_code": "SOURCE_NOT_FOUND",
                    }
                ),
                400,
            )

    def _execute_import(lib, op_id_arg: Optional[str] = None):
        with mutation_lock:
            # Re-checked under the lock right before Beets runs, so a swap
            # after the request check is narrowed (N-2).
            if move and any(not _symlink_free_below(sp, import_roots) or _tree_has_link(sp)
                            for sp in safe_paths):
                if op_id_arg:
                    update_operation(op_id_arg, "failed", error=_MOVE_LINK_ERROR, error_code="PATH_NOT_ALLOWED")
                raise _MoveSourceRefused()
            # Snapshot importer config
            orig_pretend = beets_config["import"]["pretend"].get()
            orig_copy = beets_config["import"]["copy"].get()
            orig_move = beets_config["import"]["move"].get()
            orig_write = beets_config["import"]["write"].get()
            orig_autotag = beets_config["import"]["autotag"].get()
            orig_duplicate_action = beets_config["import"]["duplicate_action"].get()
            orig_quiet = beets_config["import"]["quiet"].get()
            orig_timid = beets_config["import"]["timid"].get()
            orig_incremental = beets_config["import"]["incremental"].get()
            orig_singletons = beets_config["import"]["singletons"].get()
            orig_set_fields = beets_config["import"]["set_fields"].get()
            orig_resume = beets_config["import"]["resume"].get()
            orig_search_ids = beets_config["import"]["search_ids"].get()
            orig_quiet_fallback = beets_config["import"]["quiet_fallback"].get()
            # ImportSession forces the link modes off when move is on, and the
            # change outlives the request; an import must never link or delete.
            orig_links = {k: beets_config["import"][k].get() for k in _FORCED_OFF_IMPORT_MODES}
            # convert's early auto_convert stage runs while item.path is still
            # the source and removes it when delete_originals is set. The key
            # exists only when the convert plugin is loaded.
            convert_delete = beets_config["convert"]["delete_originals"]
            orig_convert_delete = convert_delete.get() if convert_delete.exists() else None

            try:
                beets_config["import"]["pretend"] = pretend
                beets_config["import"]["copy"] = copy
                beets_config["import"]["move"] = move
                beets_config["import"]["write"] = write
                beets_config["import"]["autotag"] = autotag
                beets_config["import"]["search_ids"] = list(search_ids)
                beets_config["import"]["quiet_fallback"] = quiet_fallback
                beets_config["import"]["duplicate_action"] = duplicate_action
                beets_config["import"]["quiet"] = True
                beets_config["import"]["timid"] = False
                beets_config["import"]["resume"] = False
                beets_config["import"]["incremental"] = incremental
                beets_config["import"]["singletons"] = singletons
                for k in _FORCED_OFF_IMPORT_MODES:
                    beets_config["import"][k] = False
                if orig_convert_delete is not None:
                    beets_config["convert"]["delete_originals"] = False
                if set_fields:
                    beets_config["import"]["set_fields"] = set_fields

                # Convert paths to bytestrings for Beets importer
                path_bytes = [util.bytestring_path(p) for p in safe_paths]
                tasks: List[Any] = []
                session = _import_session_class(
                    autotag, tasks, search_ids[0] if len(search_ids) == 1 else "", allow_missing_tracks,
                    existing_album_id if allow_missing_tracks else 0, human_confirmed,
                    fingerprint_confirmed)(
                    lib, loghandler=None, paths=path_bytes, query=None
                )
                global _IMPORTED_ALBUM_IDS
                _IMPORTED_ALBUM_IDS = imported_ids = []
                try:
                    session.run()
                finally:
                    _IMPORTED_ALBUM_IDS = None

                skipped: List[str] = []
                skipped_reasons: List[Dict[str, Any]] = []
                for task in tasks:
                    if getattr(task, "skip", False):
                        if getattr(task, "webmanager_blank_identity", False):
                            reason = "blank_identity"  # D3: no artist/album name to place it under
                        elif getattr(task, "webmanager_canonical_hold", None):
                            # ADR 0008: no verified artist folder; held for Review.
                            reason = "canonical_artist_unresolved"
                        elif getattr(task, "webmanager_duplicate", False):
                            reason = "duplicate"
                        elif getattr(task, "webmanager_plugin_skip", False):
                            # #444: an import_task_before_choice listener (e.g.
                            # badfiles' import_action_on_error: skip) vetoed the
                            # task before any match was chosen. Candidates may
                            # exist, so without this it was mislabelled
                            # no_strong_match; the veto is its own reason.
                            reason = "plugin_skip"
                        elif not getattr(task, "candidates", None):
                            reason = "no_candidates"  # nothing found, or the source was unreachable
                        else:
                            reason = "no_strong_match"
                        for tp in getattr(task, "paths", None) or []:
                            shown = util.displayable_path(tp)
                            if shown not in skipped:
                                skipped.append(shown)
                                row = {"path": shown, "reason": reason}
                                if reason == "duplicate":
                                    row["duplicate_evidence"] = getattr(task, "webmanager_duplicate_evidence", None)
                                # #829: the specific guard that refused a pinned
                                # match (set by _pinned_partial_match), surfaced so
                                # the operator's job log says which one tripped.
                                detail = getattr(task, "webmanager_pinned_reject_detail", None)
                                hold = getattr(task, "webmanager_canonical_hold", None)
                                if reason == "canonical_artist_unresolved":
                                    detail = hold["reason"]  # the resolver's stable reason code
                                    row["canonical_artist"] = hold
                                if detail:
                                    row["reason_detail"] = str(detail)
                                skipped_reasons.append(row)
                result = {
                    "success": True,
                    "imported_paths": safe_paths,
                    "autotag": autotag,
                    "quiet_fallback": quiet_fallback,
                    "search_ids": list(search_ids),
                    "duplicate_action": duplicate_action,
                    "skipped_paths": skipped,
                    "skipped": skipped_reasons,
                    "partial_matches": sum(
                        1 for t in tasks if getattr(t, "webmanager_partial_match", False)
                        and not getattr(t, "skip", False)),
                    "partial_artist_relaxed": [
                        util.displayable_path(tp) for t in tasks
                        if getattr(t, "webmanager_partial_artist_relaxed", False) and not getattr(t, "skip", False)
                        for tp in getattr(t, "paths", None) or []],
                    "confirmed_relaxed": [
                        util.displayable_path(tp) for t in tasks
                        if getattr(t, "webmanager_confirmed_relaxed", False) and not getattr(t, "skip", False)
                        for tp in getattr(t, "paths", None) or []],
                    "confirmed_fingerprint_primary": [
                        util.displayable_path(tp) for t in tasks
                        if getattr(t, "webmanager_confirmed_fingerprint_primary", False) and not getattr(t, "skip", False)
                        for tp in getattr(t, "paths", None) or []],
                    "forced_pin": [
                        util.displayable_path(tp) for t in tasks
                        if getattr(t, "webmanager_confirmed_forced", False) and not getattr(t, "skip", False)
                        for tp in getattr(t, "paths", None) or []],
                    "imported_album_ids": sorted(set(imported_ids)),
                }
                if op_id_arg:
                    update_operation(op_id_arg, "succeeded", result=result)
                return result
            except Exception:
                log.exception("Error executing non-interactive import")
                sanitized_err = "Import failed"
                sanitized_code = "IMPORT_FAILED"
                if op_id_arg:
                    update_operation(op_id_arg, "failed", error=sanitized_err, error_code=sanitized_code)
                raise
            finally:
                # Restore original importer config unconditionally
                beets_config["import"]["pretend"] = orig_pretend
                beets_config["import"]["copy"] = orig_copy
                beets_config["import"]["move"] = orig_move
                beets_config["import"]["write"] = orig_write
                beets_config["import"]["autotag"] = orig_autotag
                beets_config["import"]["duplicate_action"] = orig_duplicate_action
                beets_config["import"]["quiet"] = orig_quiet
                beets_config["import"]["timid"] = orig_timid
                beets_config["import"]["resume"] = orig_resume
                beets_config["import"]["search_ids"] = orig_search_ids
                beets_config["import"]["quiet_fallback"] = orig_quiet_fallback
                beets_config["import"]["incremental"] = orig_incremental
                beets_config["import"]["singletons"] = orig_singletons
                beets_config["import"]["set_fields"] = orig_set_fields
                for k, v in orig_links.items():
                    beets_config["import"][k] = v
                if orig_convert_delete is not None:
                    beets_config["convert"]["delete_originals"] = orig_convert_delete

    if is_async:
        lib = g.lib

        def _bg():
            try:
                _execute_import(lib, op_id)
            except Exception:
                pass

        t = threading.Thread(target=_bg, daemon=True)
        t.start()
        return jsonify({"operation_id": op_id, "status": "running"}), 202

    try:
        res = _execute_import(g.lib, op_id)
        return jsonify(res)
    except _MoveSourceRefused:
        return jsonify({"error": _MOVE_LINK_ERROR, "error_code": "PATH_NOT_ALLOWED"}), 400
    except Exception:
        return jsonify({"error": "Import failed", "error_code": "IMPORT_FAILED"}), 500


_ART_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")


def _artpath_refusal(value: Any) -> Optional[str]:
    """Why ``artpath`` may not be stored through modify, or None (#327).
    Clearing it is always allowed. Otherwise it must name an existing regular
    image file strictly inside the allowed roots with no symlink component,
    the checks relocation rollback applies to a restored cover."""
    if value in (None, "", b""):
        return None
    from . import folder_ops, relocation_ops  # they import this module
    path = os.fsdecode(value) if isinstance(value, (bytes, str)) else None
    try:
        path, _root = relocation_ops._contained(path)
    except folder_ops._Refused as exc:
        return f"artpath: {exc.message}"
    if os.path.splitext(path)[1].lower() not in _ART_EXTENSIONS:
        return "artpath is not an image file"
    if not os.path.isfile(path):
        return "artpath is not an existing file"
    return None


@webmanager_bp.route("/modify", methods=["POST"])
def run_modify():
    """Modify metadata of items or albums."""
    data = request.get_json(force=True, silent=True) or {}
    item_ids = data.get("item_ids") or []
    album_ids = data.get("album_ids") or []
    query = data.get("query")
    raw_fields = data.get("fields") or {}
    write = bool(data.get("write", True))
    move = bool(data.get("move", False))  # a move is never implied (#335)

    if not item_ids and not album_ids and not query:
        return jsonify({
            "error": "Must specify item_ids, album_ids, or query",
            "error_code": "MISSING_TARGET",
        }), 400

    if not raw_fields or not isinstance(raw_fields, dict):
        return jsonify({
            "error": "Must specify fields to modify",
            "error_code": "MISSING_FIELDS",
        }), 400

    lib = g.lib
    try:
        with mutation_lock:
            from beets.library import Album, Item

            item_fields = beets_native_fields(Item, validate_fields(raw_fields, is_album=False))
            album_fields = beets_native_fields(Album, validate_fields(raw_fields, is_album=True))

            if not item_fields and not album_fields:
                return jsonify({
                    "error": "No valid fields provided for modification",
                    "error_code": "INVALID_FIELDS",
                }), 400
            refused = _artpath_refusal(album_fields.get("artpath"))
            if refused:
                return jsonify({"error": refused, "error_code": "ARTPATH_INVALID"}), 400

            modified_items = 0
            modified_albums = 0

            # Process Items
            items_to_modify = []
            if item_ids:
                for iid in item_ids:
                    item = lib.get_item(iid)
                    if item:
                        items_to_modify.append(item)
            elif query and not album_ids:
                items_to_modify.extend(lib.items(query))

            # Process Albums
            albums_to_modify = []
            if album_ids:
                for aid in album_ids:
                    alb = lib.get_album(aid)
                    if alb:
                        albums_to_modify.append(alb)
            elif query and album_ids:
                albums_to_modify.extend(lib.albums(query))

            # Refuse, before writing anything, a field this Beets cannot store:
            # it would be saved as an unused flexible attribute and reported
            # as written although no file tag or $field changed.
            unsupported = sorted(set(
                (unsupported_fields(Item, item_fields) if items_to_modify else [])
                + (unsupported_fields(Album, album_fields) if albums_to_modify else [])))
            if unsupported:
                return jsonify({
                    "error": "This Beets version has no field for: " + ", ".join(unsupported),
                    "error_code": "UNSUPPORTED_FIELDS",
                    "fields": unsupported,
                }), 400

            if move:
                # D3: a move never places files under a blank artist/album.
                def _after(obj, fields):
                    keys = ("album", "albumartist", "artist", "album_id")
                    return {k: fields[k] if k in fields else obj.get(k) for k in keys}
                blank = [f"item {it.id}" for it in items_to_modify
                         if item_fields and item_identity_blank(_after(it, item_fields))]
                blank += [f"album {alb.id}" for alb in albums_to_modify
                          if album_fields and album_identity_blank(_after(alb, album_fields))]
                if blank:
                    return jsonify({
                        "error": "Refusing to move files under an empty or placeholder artist/album name",
                        "error_code": "BLANK_IDENTITY",
                        "targets": blank,
                    }), 409
                with canonical_path.checked_moves():  # one lookup per artist, however many targets
                    held = {f"item {it.id}": h for it in (items_to_modify if item_fields else [])
                            if (h := canonical_path.check(g.lib, it, item_fields))}
                    held.update({f"album {alb.id}": h for alb in (albums_to_modify if album_fields else [])
                                 if (h := canonical_path.check(g.lib, alb, album_fields))})
                if held:
                    return jsonify(canonical_path.refusal(held)), 409

            write_failed: List[int] = []

            def _write(it):
                try:
                    ok = it.try_write()  # Beets logs and returns False on FileOperationError
                except Exception as e:
                    log.warning("Failed to write tags to %s: %s", it.path, e)
                    ok = False
                if ok is False:
                    write_failed.append(it.id)

            for item in items_to_modify:
                if item_fields:
                    item.update(item_fields)
                    item.store()
                    if write:
                        _write(item)
                    if move:
                        try:
                            item.move()
                        except Exception as e:
                            log.warning("Failed to move item %s: %s", item.path, e)
                    modified_items += 1

            for alb in albums_to_modify:
                if album_fields:
                    alb.update(album_fields)
                    alb.store()  # inherits the fields onto the album's items
                    if write:  # like `beet modify -a`: write the items' tags
                        for it in alb.items():
                            _write(it)
                    if move:
                        try:
                            alb.move()
                        except Exception as e:
                            log.warning("Failed to move album %s: %s", alb.id, e)
                    modified_albums += 1

            if write_failed:
                return jsonify({
                    "error": "Beets saved the change but could not write the file tags",
                    "error_code": "WRITE_FAILED",
                    "item_ids": write_failed,
                }), 500

            return jsonify(
                {
                    "success": True,
                    "modified_items": modified_items,
                    "modified_albums": modified_albums,
                }
            )
    except Exception:
        log.exception("Error during modify operation")
        return jsonify({"error": "Modify operation failed", "error_code": "MODIFY_FAILED"}), 500


def _idempotency_precheck(op_type: str, data: Dict[str, Any], register: bool = True, *,
                          with_token: bool = False):
    """Shared idempotency/collision handling for destructive/long operations.

    Returns (op_id, fingerprint, early_response) -- early_response is a
    Flask response tuple to return immediately (collision, or a replay of
    an existing running/succeeded/failed operation), or None if this is a
    genuinely new operation the caller should now execute. With
    ``register=False`` an unknown key is left unregistered.

    The lookup, the reservation and the snapshot of an existing record are
    one locked step, so a key another request forgets in between can never
    let this one run unregistered (#893 review F2). ``with_token=True`` adds
    this request's reservation token (None unless it reserved), for
    :func:`forget_operation`.
    """
    op_id = request.headers.get("Idempotency-Key") or str(uuid.uuid4())
    fingerprint = compute_fingerprint(data)
    with _operations_lock:
        reg_status, existing, token = _reserve_locked(op_type, op_id, fingerprint, register)

    def done(early):
        return (op_id, fingerprint, early, token) if with_token else (op_id, fingerprint, early)

    if reg_status == "collision":
        return done((
            jsonify({
                "error": "Operation ID collision: payload does not match existing operation",
                "error_code": "OPERATION_COLLISION",
            }),
            409,
        ))

    if reg_status == "exists":
        if existing:
            if existing["status"] == "running":
                return done((jsonify({"operation_id": op_id, "status": "running"}), 202))
            if existing["status"] == "succeeded":
                return done((
                    jsonify({"operation_id": op_id, "status": "succeeded", "result": existing.get("result")}),
                    200,
                ))
            if existing["status"] == "failed":
                return done((
                    jsonify({
                        "operation_id": op_id,
                        "status": "failed",
                        "error": existing.get("error"),
                        "error_code": existing.get("error_code") or "OPERATION_FAILED",
                    }),
                    500,
                ))

    return done(None)


def _parse_id_list(data: Dict[str, Any], key: str) -> List[int]:
    raw = data.get(key) or []
    if not isinstance(raw, list):
        raise ValueError(f"{key} must be a list")
    out = []
    for v in raw:
        try:
            out.append(int(v))
        except (TypeError, ValueError):
            raise ValueError(f"{key} contains a non-integer value")
    return out


@webmanager_bp.route("/remove", methods=["POST"])
def run_remove():
    """Remove explicit items/albums from the library using Beets' own
    Item.remove()/Album.remove(). Never deletes physical files unless
    delete_files is explicitly true (default false) -- the caller (Web
    Manager) is responsible for having already obtained user/workflow
    confirmation before setting it."""
    data = request.get_json(force=True, silent=True) or {}
    try:
        item_ids = _parse_id_list(data, "item_ids")
        album_ids = _parse_id_list(data, "album_ids")
    except ValueError as ex:
        return jsonify({"error": str(ex), "error_code": "INVALID_IDS"}), 400

    if not item_ids and not album_ids:
        return jsonify({"error": "Must specify item_ids or album_ids", "error_code": "MISSING_TARGET"}), 400

    delete_files = bool(data.get("delete_files", False))

    op_id, fingerprint, early = _idempotency_precheck("remove", data)
    if early is not None:
        return early

    lib = g.lib
    removed_items = 0
    removed_albums = 0
    missing_item_ids: List[int] = []
    missing_album_ids: List[int] = []
    try:
        with mutation_lock:
            for iid in item_ids:
                item = lib.get_item(iid)
                if not item:
                    missing_item_ids.append(iid)
                    continue
                item.remove(delete=delete_files, with_album=True)
                removed_items += 1

            for aid in album_ids:
                album = lib.get_album(aid)
                if not album:
                    missing_album_ids.append(aid)
                    continue
                album.remove(delete=delete_files, with_items=True)
                removed_albums += 1

        result = {
            "success": True,
            "removed_items": removed_items,
            "removed_albums": removed_albums,
            "delete_files": delete_files,
            "missing_item_ids": missing_item_ids,
            "missing_album_ids": missing_album_ids,
        }
        update_operation(op_id, "succeeded", result=result)
        return jsonify({"operation_id": op_id, **result})
    except Exception:
        log.exception("Error during remove operation")
        update_operation(op_id, "failed", error="Remove failed", error_code="REMOVE_FAILED")
        return jsonify({"error": "Remove failed", "error_code": "REMOVE_FAILED"}), 500


@webmanager_bp.route("/move", methods=["POST"])
def run_move():
    """Move explicit items/albums using Beets' own Item.move()/Album.move()
    and configured path templates. Never accepts an arbitrary destination
    path -- Beets' own config remains the sole authority for where files
    land."""
    data = request.get_json(force=True, silent=True) or {}
    try:
        item_ids = _parse_id_list(data, "item_ids")
        album_ids = _parse_id_list(data, "album_ids")
    except ValueError as ex:
        return jsonify({"error": str(ex), "error_code": "INVALID_IDS"}), 400

    if not item_ids and not album_ids:
        return jsonify({"error": "Must specify item_ids or album_ids", "error_code": "MISSING_TARGET"}), 400

    op_id, fingerprint, early = _idempotency_precheck("move", data)
    if early is not None:
        return early

    lib = g.lib
    moved_items = 0
    moved_albums = 0
    missing_item_ids: List[int] = []
    missing_album_ids: List[int] = []
    blank_item_ids: List[int] = []
    blank_album_ids: List[int] = []
    try:
        with mutation_lock:
            # ADR 0008: nothing moves when an artist folder does not resolve.
            with canonical_path.checked_moves():  # one lookup per artist, however many targets
                held = {f"item {i.id}": h for i in (lib.get_item(x) for x in item_ids)
                        if i and (h := canonical_path.check(lib, i))}
                held.update({f"album {a.id}": h for a in (lib.get_album(x) for x in album_ids)
                             if a and (h := canonical_path.check(lib, a))})
            if held:
                body = canonical_path.refusal(held)
                update_operation(op_id, "failed", error=body["error"], error_code=body["error_code"])
                return jsonify(body), 409
            for iid in item_ids:
                item = lib.get_item(iid)
                if not item:
                    missing_item_ids.append(iid)
                    continue
                if item_identity_blank(item):  # D3: left where it is
                    blank_item_ids.append(iid)
                    continue
                item.move()
                moved_items += 1

            for aid in album_ids:
                album = lib.get_album(aid)
                if not album:
                    missing_album_ids.append(aid)
                    continue
                if album_identity_blank(album):
                    blank_album_ids.append(aid)
                    continue
                album.move()
                moved_albums += 1

        result = {
            "success": True,
            "moved_items": moved_items,
            "moved_albums": moved_albums,
            "missing_item_ids": missing_item_ids,
            "missing_album_ids": missing_album_ids,
            "blank_identity_item_ids": blank_item_ids,
            "blank_identity_album_ids": blank_album_ids,
        }
        update_operation(op_id, "succeeded", result=result)
        return jsonify({"operation_id": op_id, **result})
    except Exception:
        log.exception("Error during move operation")
        update_operation(op_id, "failed", error="Move failed", error_code="MOVE_FAILED")
        return jsonify({"error": "Move failed", "error_code": "MOVE_FAILED"}), 500


def _canonical_refusal(ex) -> Dict[str, Any]:
    """The CANONICAL_ARTIST_UNRESOLVED body for a refusal raised inside a plugin call."""
    return canonical_path.refusal({getattr(ex, "target", "") or "target": {"reason": ex.reason}})


def _run_plugin_gated_operation(op_type: str, capability_name: str, validate_and_build_fn):
    """Shared async-capable transport for plugin-gated operations (mbsync,
    fetchart, embedart, lastgenre): request validation happens up front
    (before any operation is registered) so a malformed request gets a
    clean 400, not a registered-then-failed operation; idempotency/
    collision handling; a capability pre-check so an unavailable plugin
    fails with a stable error rather than a generic 500; and the Phase 1
    async/operation-poll pattern for calls that could outlive a normal
    request. `validate_and_build_fn(data)` must return a zero-argument
    callable to execute, or raise ValueError for a bad request.
    """
    data = request.get_json(force=True, silent=True) or {}

    try:
        fn = validate_and_build_fn(data)
    except ValueError as ex:
        return jsonify({"error": str(ex), "error_code": "INVALID_REQUEST"}), 400

    if not plugin_ops.is_capability_available(capability_name):
        return jsonify({
            "error": f"{capability_name} plugin is not loaded or configured on this Beets server",
            "error_code": "CAPABILITY_UNAVAILABLE",
        }), 409

    op_id, fingerprint, early = _idempotency_precheck(op_type, data)
    if early is not None:
        return early

    is_async = request.headers.get("Prefer") == "respond-async" or bool(data.get("async", False))

    def _execute():
        with mutation_lock:
            return fn()

    if is_async:
        def _bg():
            try:
                result = _execute()
                update_operation(op_id, "succeeded", result=result)
            except canonical_path.CanonicalArtistUnresolved as ex:
                body = _canonical_refusal(ex)
                update_operation(op_id, "failed", error=body["error"], error_code=body["error_code"])
            except (plugin_ops.PluginCapabilityError, plugin_ops.PluginIncompatibleError) as ex:
                update_operation(op_id, "failed", error=str(ex), error_code="CAPABILITY_UNAVAILABLE")
            except Exception:
                log.exception("Error executing async %s operation", op_type)
                update_operation(op_id, "failed", error=f"{op_type} failed", error_code=f"{op_type.upper()}_FAILED")

        t = threading.Thread(target=_bg, daemon=True)
        t.start()
        return jsonify({"operation_id": op_id, "status": "running"}), 202

    try:
        result = _execute()
        update_operation(op_id, "succeeded", result=result)
        return jsonify({"operation_id": op_id, "status": "succeeded", "result": result})
    except canonical_path.CanonicalArtistUnresolved as ex:
        body = _canonical_refusal(ex)
        update_operation(op_id, "failed", error=body["error"], error_code=body["error_code"])
        return jsonify(body), 409
    except (plugin_ops.PluginCapabilityError, plugin_ops.PluginIncompatibleError) as ex:
        update_operation(op_id, "failed", error=str(ex), error_code="CAPABILITY_UNAVAILABLE")
        return jsonify({"error": str(ex), "error_code": "CAPABILITY_UNAVAILABLE"}), 409
    except Exception:
        log.exception("Error executing %s operation", op_type)
        update_operation(op_id, "failed", error=f"{op_type} failed", error_code=f"{op_type.upper()}_FAILED")
        return jsonify({"error": f"{op_type} failed", "error_code": f"{op_type.upper()}_FAILED"}), 500


@webmanager_bp.route("/mbsync", methods=["POST"])
def run_mbsync_route():
    """Sync metadata from MusicBrainz for explicit items/albums using the
    real Beets mbsync plugin (never a hand-rolled reimplementation)."""
    lib = g.lib

    def _build(data):
        item_ids = _parse_id_list(data, "item_ids")
        album_ids = _parse_id_list(data, "album_ids")
        if not item_ids and not album_ids:
            raise ValueError("Must specify item_ids or album_ids")
        move = bool(data.get("move", False))
        pretend = bool(data.get("pretend", False))
        write = bool(data.get("write", True))
        return lambda: plugin_ops.run_mbsync(
            lib, item_ids=item_ids, album_ids=album_ids, move=move, pretend=pretend, write=write
        )

    return _run_plugin_gated_operation("mbsync", "mbsync", _build)


# The one library-wide mbsync that may run (plugin 1.13.0): its operation id
# and cancel event, under _library_sync_lock.
_library_sync: Dict[str, Any] = {}
_library_sync_lock = threading.Lock()


@webmanager_bp.route("/mbsync/library", methods=["POST"])
def run_mbsync_library_route():
    """Run Beets' own mbsync over the whole library in the background
    (always async: it can take hours). Tag writes follow Beets' own
    import.write, as `beet mbsync` with no options does; files are never
    moved (import.move is ignored -- moving files is the relocation
    workflow's job, which records old paths). Only one runs at a time;
    another start answers 409 ALREADY_RUNNING. Poll GET /operations/<id>;
    POST /mbsync/library/<id>/cancel stops it after the current album."""
    if not plugin_ops.is_capability_available("mbsync"):
        return jsonify({
            "error": "mbsync plugin is not loaded or configured on this Beets server",
            "error_code": "CAPABILITY_UNAVAILABLE",
        }), 409
    from beets import ui

    with _library_sync_lock:
        running = _library_sync.get("op_id")
        if running and request.headers.get("Idempotency-Key") != running:
            return jsonify({"error": "A library-wide MusicBrainz sync is already running",
                            "error_code": "ALREADY_RUNNING", "operation_id": running}), 409
        op_id, _, early = _idempotency_precheck("mbsync_library", {})
        if early is not None:
            return early
        cancel = threading.Event()
        _library_sync.update(op_id=op_id, cancel=cancel)
    lib = g.lib
    move, write = False, bool(ui.should_write())

    def _bg():
        bind_music_dir(lib)
        try:
            result = plugin_ops.run_mbsync_library(
                lib, write, cancel, mutation_lock,
                progress=lambda r: update_operation(op_id, "running", result=r))
            if result.get("aborted"):
                update_operation(op_id, "failed", result=result, error_code="MBSYNC_ABORTED",
                                 error=f"Stopped after {plugin_ops.MAX_CONSECUTIVE_FAILURES} albums in a row failed")
            else:
                update_operation(op_id, "succeeded", result=result)
        except (plugin_ops.PluginCapabilityError, plugin_ops.PluginIncompatibleError) as ex:
            update_operation(op_id, "failed", error=str(ex), error_code="CAPABILITY_UNAVAILABLE")
        except Exception:
            log.exception("Error during library-wide mbsync")
            update_operation(op_id, "failed", error="Library mbsync failed", error_code="MBSYNC_LIBRARY_FAILED")
        finally:
            with _library_sync_lock:
                if _library_sync.get("op_id") == op_id:
                    _library_sync.clear()

    threading.Thread(target=_bg, daemon=True).start()
    return jsonify({"operation_id": op_id, "status": "running", "write": write, "move": move}), 202


@webmanager_bp.route("/mbsync/library/<string:op_id>/cancel", methods=["POST"])
def cancel_mbsync_library_route(op_id: str):
    """Ask the running library sync to stop after the album it is on."""
    with _library_sync_lock:
        if _library_sync.get("op_id") != op_id:
            return jsonify({"error": "That library sync is not running", "error_code": "NOT_RUNNING"}), 409
        _library_sync["cancel"].set()
    return jsonify({"operation_id": op_id, "status": "cancelling"}), 202


@webmanager_bp.route("/fetchart", methods=["POST"])
def run_fetchart_route():
    """Fetch cover art for explicit albums using the real Beets fetchart
    plugin and its own configured sources (never an arbitrary user URL)."""
    lib = g.lib

    def _build(data):
        album_ids = _parse_id_list(data, "album_ids")
        if not album_ids:
            raise ValueError("Must specify album_ids")
        force = bool(data.get("force", False))
        return lambda: plugin_ops.run_fetchart(lib, album_ids, force=force)

    return _run_plugin_gated_operation("fetchart", "fetchart", _build)


@webmanager_bp.route("/embedart", methods=["POST"])
def run_embedart_route():
    """Embed each album's existing artwork into its items' tags using the
    real Beets embedart plugin."""
    lib = g.lib

    def _build(data):
        album_ids = _parse_id_list(data, "album_ids")
        if not album_ids:
            raise ValueError("Must specify album_ids")
        return lambda: plugin_ops.run_embedart(lib, album_ids)

    return _run_plugin_gated_operation("embedart", "embedart", _build)


@webmanager_bp.route("/lastgenre", methods=["POST"])
def run_lastgenre_route():
    """Repair genre tags for explicit albums using the real Beets lastgenre
    plugin."""
    lib = g.lib

    def _build(data):
        album_ids = _parse_id_list(data, "album_ids")
        if not album_ids:
            raise ValueError("Must specify album_ids")
        force = bool(data.get("force", False))
        return lambda: plugin_ops.run_lastgenre(lib, album_ids, force=force)

    return _run_plugin_gated_operation("lastgenre", "lastgenre", _build)


@webmanager_bp.route("/mbsubmit", methods=["POST"])
def run_mbsubmit_route():
    """Submit AcoustID fingerprints for explicit items using the real Beets
    chroma plugin's submit_items()."""
    lib = g.lib

    def _build(data):
        item_ids = _parse_id_list(data, "item_ids")
        if not item_ids:
            raise ValueError("Must specify item_ids")
        api_key = data.get("api_key") or None
        return lambda: plugin_ops.run_mbsubmit(lib, item_ids, api_key=api_key)

    return _run_plugin_gated_operation("mbsubmit", "mbsubmit", _build)


# Routes defined in sibling modules register on webmanager_bp at import time.
from . import replace_ops  # noqa: E402,F401
from . import remove_ops  # noqa: E402,F401
from . import merge_ops  # noqa: E402,F401
from . import untracked_ops  # noqa: E402,F401
from . import folder_ops  # noqa: E402,F401
from . import art_ops  # noqa: E402,F401
from . import restore_ops  # noqa: E402,F401
from . import relocation_ops  # noqa: E402,F401
from . import read_ops  # noqa: E402,F401
