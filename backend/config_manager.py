"""Configuration Manager for Beets config.yaml.

Provides:
- CAS (Compare-And-Swap) revision checking to prevent concurrent edits.
- YAML structure validation before saving.
- Atomic file writes with fsync to avoid partial writes.
- Automatic backups on modification and rollback support.
- Zero direct SQLite access.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import posixpath
import re
import secrets
import stat
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

import yaml

log = logging.getLogger("beets.config_manager")

DEFAULT_CONFIG_PATH = "/config/config.yaml"


class ConfigError(Exception):
    """Base exception for config management errors."""

    def __init__(self, message: str, error_code: str = "CONFIG_ERROR", status_code: int = 400):
        super().__init__(message)
        self.error_code = error_code
        self.status_code = status_code


class ConfigConflictError(ConfigError):
    """Raised when expected_revision does not match the current revision."""

    def __init__(self, message: str = "Configuration has been modified by another process. Please refresh and try again."):
        super().__init__(message, error_code="CONFIG_REVISION_MISMATCH", status_code=409)


# #463 NB2: the fixed, curated validation reasons that are safe to surface to
# the browser. They describe only shape/size, never config values. Every other
# ConfigValidationError message (notably "Invalid YAML syntax: <exc>", which
# quotes the offending line and can contain secret values) is NEVER logged or
# returned -- it lives only on the in-memory exception object -- and the client
# sees the generic message instead. (The YAMLError branch logs only the error
# type + line/column, never the parser snippet.)
SAFE_CONFIG_REASONS = frozenset({
    "Config content cannot be empty",
    "Config is larger than 1 MiB",
    "YAML aliases (*name) are not supported; write the value out in full",
    "Config keys must be text",
    "Configuration root must be a YAML mapping/dictionary",
    "Invalid YAML: nested too deeply",
    "Invalid YAML: a value could not be read (for example an impossible date)",
    "Invalid YAML after restoring redacted secrets",
})


class ConfigValidationError(ConfigError):
    """Raised when configuration content fails YAML syntax validation.

    ``safe_reason`` is the curated, secret-free reason surfaced to the client;
    it defaults to ``message`` but is kept only if it is one of the fixed
    ``SAFE_CONFIG_REASONS`` (so a raw parser excerpt can never leak). The full
    ``message`` is retained only on this in-memory exception object -- it is
    never written to a log or returned to the client."""

    def __init__(self, message: str, safe_reason: Optional[str] = None):
        super().__init__(message, error_code="CONFIG_INVALID_YAML", status_code=400)
        candidate = message if safe_reason is None else safe_reason
        self.safe_reason = candidate if candidate in SAFE_CONFIG_REASONS else None


class ConfigCodeExecutionEditRefused(ConfigError):
    """ADR 0006: with Beets in-process, whatever config.yaml makes Beets run
    runs inside Web Manager, so the browser may change only the allowlisted
    settings below (EMBEDDED_EDITABLE_*)."""

    def __init__(self, keys: list):
        shown = ", ".join(keys[:5]) + (f" and {len(keys) - 5} more" if len(keys) > 5 else "")
        super().__init__(
            f"Refused from the web: {shown}. Beets runs inside Web Manager, so the browser may "
            "change only the settings listed in docs/CONFIGURATION.md. Edit config.yaml directly "
            "on the server and restart Web Manager.",
            error_code="CONFIG_CODE_EXECUTION_EDIT_REFUSED", status_code=403)


# Fail-closed allowlist for embedded mode (S1 on #457). A denylist missed
# `inline` expressions and plugin command options (convert, replaygain,
# badfiles, duplicates.checksum, mbsubmit.picard_path, ...), so anything not
# named here is refused. Plugins that may be ADDED: none runs an external
# command or a user-written expression from config.yaml (checked against the
# pinned Beets; chroma runs the fixed `fpcalc` helper, and fetchart's
# `cover_art_url` source fetches URLs read from file tags, outside
# provider_boundary). Removing any plugin is allowed.
EMBEDDED_SAFE_PLUGINS = frozenset({
    "web", "webmanager", "discpath", "musicbrainz", "fetchart", "embedart", "scrub", "zero",
    "ftintitle", "fromfilename", "mbsync", "chroma", "lastgenre", "discogs", "deezer",
    "spotify", "listenbrainz", "lyrics", "parentwork",
})
# Top-level keys whose whole subtree the browser may change...
EMBEDDED_EDITABLE_KEYS = frozenset({
    "import", "match", "paths", "ui", "ignore", "ignore_hidden", "threaded",
    "timeout", "per_disc_numbering", "original_date", "artist_credit", "va_name",
    "asciify_paths", "art_filename", "max_filename_length", "id3v23", "overwrite_null",
    "format_item", "format_album", "time_format", "sort_item", "sort_album",
    "sort_case_insensitive", "acoustid",
}) | (EMBEDDED_SAFE_PLUGINS - {"web", "webmanager"})
# ...except these: file paths Beets writes or reads, and outbound hosts.
# #461: `import.set_fields` can set any field, `path` included, before the
# import moves or copies the file. Top-level `replace` is not
# editable either: its rules (`[\/]`, `^\.`) are what keep `paths` and
# `art_filename` results inside `directory` (Beets 2.14.1 Item.destination,
# Album.art_destination), and templates stay editable only while it is not.
EMBEDDED_LOCKED_PATHS = (
    ("import", "log"), ("import", "set_fields"), ("musicbrainz", "host"), ("musicbrainz", "https"),
    ("lastgenre", "whitelist"), ("lastgenre", "canonical"), ("fetchart", "fallback"), ("lyrics", "lrcmux"),
    ("discogs", "tokenfile"), ("spotify", "tokenfile"),
)


def _plugin_names(value: Any) -> set:
    if isinstance(value, str):
        return set(value.split())
    if isinstance(value, list):
        return {str(v) for v in value}
    return set()


# #463 NB1: real config.yaml nests only a few levels; nesting past this is
# treated as unverifiable and refused (see _changed_paths / _DiffWalkBounded).
_MAX_DIFF_DEPTH = 100


class _DiffWalkBounded(Exception):
    """#463 NB1: the diff walk hit its id()-visited / depth bound, so a
    maliciously aliased or deeply nested stored config could not be fully
    compared. ``refuse_code_execution_edits`` turns this into a refusal (fail
    closed); a normal (alias-free, shallow) config never reaches it."""


def _values_equal(old: Any, new: Any, _depth: int = 0, _seen: Optional[set] = None) -> bool:
    """Bounded structural equality for the non-dict *leaves* of the diff walk
    (scalars, and the lists / nested mappings reached inside them).

    #463 NB1: mirrors ``==`` for every normal value, but -- like
    ``_changed_paths`` -- tracks each container node by ``id()`` and caps
    nesting at ``_MAX_DIFF_DEPTH``, raising ``_DiffWalkBounded`` on a shared/
    aliased node revisit or over-deep nesting rather than letting an aliased
    doubling list (exponential ``==``) or a mutually-recursive list
    (``RecursionError``) do unbounded work. A normal (alias-free, shallow) value
    never hits the bound, so the boolean is identical to ``old == new``."""
    if old is new:
        return True
    old_is_dict, new_is_dict = isinstance(old, dict), isinstance(new, dict)
    old_is_list, new_is_list = isinstance(old, list), isinstance(new, list)
    if not (old_is_dict and new_is_dict) and not (old_is_list and new_is_list):
        # Type-strict (#892 security F2): `true == 1 == 1.0` in Python, but Beets
        # reads them as different strings, so a type change is a change.
        return type(old) is type(new) and old == new  # scalar, or mismatched container types -- cheap
    if _seen is None:
        _seen = set()
    node = (id(old), id(new))
    if _depth > _MAX_DIFF_DEPTH or node in _seen:
        raise _DiffWalkBounded()
    _seen.add(node)
    if old_is_list:
        return len(old) == len(new) and all(
            _values_equal(x, y, _depth + 1, _seen) for x, y in zip(old, new))
    return old.keys() == new.keys() and all(
        _values_equal(old[k], new[k], _depth + 1, _seen) for k in old)


def _changed_paths(old: Any, new: Any, path: tuple = (), _seen: Optional[set] = None, _depth: int = 0) -> list:
    """Every path whose value differs. A dict on either side is walked key by
    key (a missing or non-dict side counts as empty), so a whole new section
    still reports each key inside it. Lists and scalars are compared whole (a
    changed list reports its own path, not per-index).

    #463 NB1: bounded so it cannot do unbounded work on a maliciously aliased
    or deeply nested STORED config -- ``refuse_code_execution_edits``
    ``safe_load``s the old text with no shape check, reachable only by a
    server-side file write (the browser path rejects aliased/over-deep YAML at
    validation). Aliased nodes load as the *same* object, so every dict node is
    tracked by ``id()`` and nesting is capped at ``_MAX_DIFF_DEPTH``; revisiting
    a node, or exceeding the depth, raises ``_DiffWalkBounded``, which the
    caller refuses. This fails CLOSED and never silently allows -- in
    particular it cannot let a revisited alias hide a locked descendant under a
    second key. Dict equality is tested by the per-key walk (never a recursive
    dict ``==``), and list/scalar leaves go through ``_values_equal``, which is
    bounded the same way -- so no crafted container (aliased or recursive dict
    *or* list) makes equality itself do unbounded work before the bound trips.
    A normal config has no shared nodes and nests only a few levels, so it never
    hits the bound and its reported paths are identical to the unbounded walk."""
    old_is_dict = isinstance(old, dict)
    new_is_dict = isinstance(new, dict)
    if not old_is_dict and not new_is_dict:
        return [] if _values_equal(old, new, _depth) else [path]
    if _seen is None:
        _seen = set()
    node = (id(old), id(new))
    if _depth > _MAX_DIFF_DEPTH or node in _seen:
        raise _DiffWalkBounded()
    _seen.add(node)
    if old is new:
        return []
    out = [path] if not (old_is_dict and new_is_dict) else []
    a = old if old_is_dict else {}
    b = new if new_is_dict else {}
    for key in list(a) + [k for k in b if k not in a]:
        out += _changed_paths(a.get(key), b.get(key), path + (key,), _seen, _depth + 1)
    return out


def _effective_plugins(doc: Dict[str, Any]) -> Optional[set]:
    """Plugins Beets would load from ``doc``: `plugins:` (Beets' default list,
    `musicbrainz`, when the key is absent) minus `disabled_plugins:`. None
    when `disabled_plugins` is neither a list nor a string (Beets cannot read
    it, so nothing is known to load)."""
    listed = _plugin_names(doc.get("plugins")) if "plugins" in doc else {"musicbrainz"}
    disabled = doc.get("disabled_plugins")
    if disabled is not None and not isinstance(disabled, (str, list)):
        return None
    return listed - _plugin_names(disabled)


def _disabled_plugins_refusals(old: Dict[str, Any], new: Dict[str, Any]) -> list:
    """#892: a `disabled_plugins` edit may disable more plugins, and may
    un-disable plugins (or replace an invalid value with a list) only when
    every plugin it makes load is in EMBEDDED_SAFE_PLUGINS. The new value
    must itself be a list or a string."""
    new_value = new.get("disabled_plugins")
    after = _effective_plugins(new)
    if after is None or (isinstance(new_value, list) and not all(isinstance(p, str) for p in new_value)):
        # F2: Beets stringifies elements (`true` -> "True"), so only names.
        return ["disabled_plugins (must be a list of plugin names)"]
    # F1: an `include:`d file (or Beets' own defaults) can list plugins this
    # file does not show, so the model below is not enough on its own: a name
    # outside EMBEDDED_SAFE_PLUGINS never leaves disabled_plugins from the web.
    refused = set(_plugin_names(old.get("disabled_plugins")) - _plugin_names(new_value)) - EMBEDDED_SAFE_PLUGINS
    before = _effective_plugins(old)
    if before is None:  # invalid before: nothing loaded
        if "include" in old or "include" in new:
            # The effective set cannot be modelled through included files.
            return ["disabled_plugins (config.yaml has `include:`; edit it on the server)"]
        before = set()
    refused |= (after - before) - EMBEDDED_SAFE_PLUGINS
    return sorted(f"the {p} plugin" for p in refused)


def _edit_allowed(path: tuple) -> bool:
    if not path or not isinstance(path[0], str) or path[0] not in EMBEDDED_EDITABLE_KEYS:
        return False
    return not any(path[:len(lock)] == lock for lock in EMBEDDED_LOCKED_PATHS)


def refuse_code_execution_edits(old_text: str, new_text: str) -> None:
    """Raise ConfigCodeExecutionEditRefused unless
    every difference between ``old_text`` and ``new_text`` is an allowlisted
    setting or the addition of an allowlisted plugin. Settings that do not
    change (a file that already has hooks) pass. Unparseable YAML is refused."""
    if old_text == new_text:
        return
    def load(text: str) -> Dict[str, Any]:
        try:
            data = yaml.safe_load(text or "")
        except (yaml.YAMLError, ValueError, OverflowError, RecursionError):
            raise ConfigCodeExecutionEditRefused(["a config.yaml that does not parse"]) from None
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise ConfigCodeExecutionEditRefused(["a config.yaml that is not a mapping"])
        return data
    old, new = load(old_text), load(new_text)
    # #461 F2: Beets' default `replace` rules keep path templates inside
    # `directory`; a custom set (here or in an included file) is not checked,
    # so templates are then edited on the server only.
    custom_replace = "replace" in old or "include" in old
    refused = []
    try:
        changed = _changed_paths(old, new)
    except (_DiffWalkBounded, RecursionError):
        # #463 NB1: a maliciously aliased or deeply nested STORED config could
        # not be fully compared within the diff-walk bound (the bound raises
        # _DiffWalkBounded; RecursionError is a belt-and-suspenders for any
        # unbounded recursion the bound somehow missed). Fail closed: refuse
        # rather than risk an unverified (possibly code-executing) edit.
        raise ConfigCodeExecutionEditRefused(
            ["a config.yaml too aliased or deeply nested to verify"]) from None
    if any(path[:1] == ("disabled_plugins",) for path in changed):
        refused += _disabled_plugins_refusals(old, new)
    for path in changed:
        if path[:1] == ("disabled_plugins",):
            continue
        if path == ("plugins",):
            added = _plugin_names(new.get("plugins")) - _plugin_names(old.get("plugins"))
            refused += sorted(f"the {p} plugin" for p in added - EMBEDDED_SAFE_PLUGINS)
        elif not _edit_allowed(path) or (custom_replace and path[0] in ("paths", "art_filename")):
            refused.append(".".join(str(k) for k in path))
    if refused:
        raise ConfigCodeExecutionEditRefused(refused)


# #324 F5: the revision is an HMAC under a per-process random key, not a bare
# sha256 of the plaintext, so a revision returned to the browser cannot be
# used offline to confirm a guess of a low-entropy secret in config.yaml.
# A restart changes every revision: an editor left open across a restart
# gets a 409 and reloads.
_REVISION_KEY = secrets.token_bytes(32)

# #324 F4: one lock for every Web Manager config.yaml writer (the editor's
# save/revert here and beets_plugins._write_config_text).
CONFIG_WRITE_LOCK = threading.RLock()


def compute_revision(content: str) -> str:
    """Revision token for configuration content (HMAC-SHA256, hex)."""
    return hmac.new(_REVISION_KEY, content.encode("utf-8"), hashlib.sha256).hexdigest()


def revision_matches(expected: str, content: str) -> bool:
    return hmac.compare_digest(str(expected or "").strip().lower(), compute_revision(content))


def _write_backups(cfg: Path, text: str) -> None:
    """Back up ``text`` (the snapshot the revision check ran on) to
    ``config.yaml.bak`` and a timestamped copy, both created 0600 via O_EXCL
    and never written through a symlink (#183 S-4). A failure is logged;
    the save goes ahead, as before."""
    from backend import config_layers
    try:
        config_layers.replace_private_file(get_config_backup_path(cfg), text)
        config_layers.create_private_file(cfg.with_name(f"{cfg.name}.bak.{int(time.time())}"), text, unique=True)
    except Exception as exc:
        log.warning("Failed to create config backup for %s: %s", cfg.name, type(exc).__name__)
    _prune_timestamped_backups(cfg)


# #324 N-2: each save leaves a timestamped copy of config.yaml (secrets
# included); keep only the newest few. config.yaml.bak (the revert source)
# is a separate file and is never pruned.
KEEP_TIMESTAMPED_BACKUPS = 10


def _prune_timestamped_backups(cfg: Path, keep: int = KEEP_TIMESTAMPED_BACKUPS) -> None:
    pattern = re.compile(re.escape(cfg.name) + r"\.bak\.(\d+)(?:-(\d+))?")
    found = []
    try:
        for entry in os.scandir(cfg.parent):
            m = pattern.fullmatch(entry.name)
            if m and entry.is_file(follow_symlinks=False):
                found.append(((int(m.group(1)), int(m.group(2) or 0)), entry.path))
    except OSError as exc:
        log.warning("Could not list config backups for pruning: %s", type(exc).__name__)
        return
    for _key, path in sorted(found)[:-keep]:
        try:
            os.unlink(path)
        except OSError as exc:
            log.warning("Could not prune an old config backup: %s", type(exc).__name__)


DEFAULT_CONFIG_DIR = "/config"


# The one browser-facing text for a refused BEETS_CONFIG (SEC-237-1): a
# constant, never str(exc), so no path or exception detail reaches a response.
CONFIG_PATH_ERROR_MESSAGE = (
    "BEETS_CONFIG must be an absolute path to a file directly inside the Beets config "
    "directory (BEETSDIR); refusing to read or write another file."
)


class ConfigPathError(ConfigError):
    """The configured Beets config location is unusable (relative, or outside
    the Beets config directory). Fails closed instead of reading or writing
    some other file and reporting success."""

    def __init__(self, message: str):
        # 409, not 500: a setup state the user must fix (BEETS_CONFIG /
        # BEETSDIR), not a server fault.
        super().__init__(message, error_code="CONFIG_PATH_INVALID", status_code=409)


class ConfigNotFoundError(ConfigError):
    def __init__(self, message: str = "Beets config.yaml was not found at the configured path."):
        super().__init__(message, error_code="CONFIG_NOT_FOUND", status_code=404)


def _config_dir() -> str:
    raw = (os.environ.get("BEETSDIR") or "").strip()
    return raw if raw.startswith("/") else DEFAULT_CONFIG_DIR


def get_config_path() -> Path:
    """Resolve the active Beets configuration file path.

    The source is ``BEETS_CONFIG`` -- the container path of config.yaml
    (default ``/config/config.yaml``). ``BEETS_CONFIG_PATH`` is the HOST-side
    Compose bind-mount source and is deliberately never read here: earlier
    releases did, so a saved ``BEETS_CONFIG_PATH=./beets`` made the config
    editor read an empty file and "save" into the container's /app directory.

    Raises ConfigPathError for a relative path or one outside the Beets
    config directory (``BEETSDIR``, default ``/config``).
    """
    raw = (os.environ.get("BEETS_CONFIG") or "").strip() or DEFAULT_CONFIG_PATH
    if not raw.startswith("/"):
        raise ConfigPathError("BEETS_CONFIG must be an absolute container path (e.g. /config/config.yaml).")
    config_dir = posixpath.normpath(_config_dir())
    target = posixpath.normpath(raw)
    if posixpath.dirname(target) != config_dir:
        # F8: the message reaches the browser; never echo BEETSDIR.
        raise ConfigPathError(
            "BEETS_CONFIG must point to a file directly inside the Beets config directory "
            "(BEETSDIR); refusing to read or write another file."
        )
    # Lexical containment is not enough: a symlinked config.yaml (or config
    # dir) could still resolve elsewhere. Compare resolved real paths too.
    if os.path.dirname(os.path.realpath(target)) != os.path.realpath(config_dir):
        raise ConfigPathError(
            "BEETS_CONFIG resolves outside the Beets config directory "
            "(BEETSDIR); refusing to read or write another file."
        )
    return Path(target)


def get_config_backup_path(config_path: Optional[Path] = None) -> Path:
    """Resolve the active Beets configuration backup file path."""
    cfg = config_path or get_config_path()
    return cfg.with_suffix(".yaml.bak")


MAX_CONFIG_BYTES = 1024 * 1024
_YAML_TEXT_KEY_TAGS = ("tag:yaml.org,2002:str", "tag:yaml.org,2002:merge")


def _yaml_shape_error(content: str) -> str:
    """#461 F3: checked on the node graph, before anything is constructed.
    Aliases load as shared references (merge keys copy them), so a few lines
    can make construction and the embedded guard's diff walk exponential, and
    non-text keys can collide in one hash bucket. Beets' config needs neither."""
    if len(content.encode("utf-8", "replace")) > MAX_CONFIG_BYTES:
        return "Config is larger than 1 MiB"
    root = yaml.compose(content)
    seen, stack = set(), [root] if root is not None else []
    while stack:
        node = stack.pop()
        if id(node) in seen:
            return "YAML aliases (*name) are not supported; write the value out in full"
        seen.add(id(node))
        if isinstance(node, yaml.MappingNode):
            for key, value in node.value:
                if not (isinstance(key, yaml.ScalarNode) and key.tag in _YAML_TEXT_KEY_TAGS):
                    return "Config keys must be text"
                stack.append(value)
        elif isinstance(node, yaml.SequenceNode):
            stack.extend(node.value)
    return ""


def validate_config_yaml(content: str) -> Tuple[bool, str]:
    """Validate that content is parseable YAML mapping."""
    if not content or not content.strip():
        return False, "Config content cannot be empty"
    try:
        shape_error = _yaml_shape_error(content)
        if shape_error:
            return False, shape_error
        parsed = yaml.safe_load(content)
        if parsed is not None and not isinstance(parsed, dict):
            return False, "Configuration root must be a YAML mapping/dictionary"
        return True, ""
    except RecursionError:
        return False, "Invalid YAML: nested too deeply"
    except (ValueError, OverflowError):
        return False, "Invalid YAML: a value could not be read (for example an impossible date)"
    except yaml.YAMLError as exc:
        # #463 NB2: the parser message (str(exc) / get_snippet()) quotes the
        # offending source line, which may hold a secret config value, so it is
        # NEVER logged or returned. Log only a secret-free summary -- the error
        # type and the mark's line/column -- and give the client the generic
        # message (safe_reason stays unset because this string is not in the
        # SAFE_CONFIG_REASONS allowlist).
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark is not None else ""
        log.warning("Config YAML parse error (%s%s); detail withheld to avoid logging secret config values", type(exc).__name__, where)
        return False, f"Invalid YAML syntax: {exc}"


def get_config(config_path: Optional[Path] = None) -> Dict[str, Any]:
    """Read the current configuration, its revision hash, and backup state."""
    explicit = config_path is not None
    cfg = config_path or get_config_path()
    if not explicit and not (cfg.exists() and cfg.is_file()):
        raise ConfigNotFoundError()
    content = ""
    if cfg.exists() and cfg.is_file():
        try:
            content = cfg.read_text(encoding="utf-8")
        except Exception as exc:
            log.warning("Failed to read config file %s: %s", cfg, exc)
            content = ""

    rev = compute_revision(content)
    bak = get_config_backup_path(cfg)
    has_backup = bak.exists() and bak.is_file()
    backup_ts = None
    if has_backup:
        try:
            backup_ts = bak.stat().st_mtime
        except Exception:
            pass

    return {
        "content": content,
        "revision": rev,
        "has_backup": has_backup,
        "backup_ts": backup_ts,
    }


def _replace_config_file(cfg: Path, text: str) -> None:
    """Atomically replace ``cfg`` with ``text``, keeping its file mode.

    config.yaml holds Beets' secrets, which Beets reads as plain YAML, so the
    protection is the file mode. The unique temp file is created 0600
    (mkstemp) and gets the current file's mode before the replace, so a 0600
    config.yaml never becomes umask-readable (it did when the temp file was
    created with open()). A missing or non-regular file gets 0600.

    The editor works on universal-newline text; a file that used CRLF keeps
    CRLF (#324 N-3), and the revision stays computed on the LF form that
    GET returns."""
    crlf = False
    try:
        st = os.lstat(cfg)
        mode = (st.st_mode & 0o7777) if stat.S_ISREG(st.st_mode) else 0o600
        if stat.S_ISREG(st.st_mode):
            with open(cfg, "rb") as current:
                crlf = b"\r\n" in current.read()
    except FileNotFoundError:
        mode = 0o600
    if crlf:
        text = text.replace("\r\n", "\n").replace("\n", "\r\n")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{cfg.name}.", suffix=".tmp", dir=str(cfg.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, str(cfg))
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def save_config(
    content: str,
    expected_revision: Optional[str] = None,
    config_path: Optional[Path] = None,
    merge_stored: Optional[Callable[[str], str]] = None,
) -> Dict[str, Any]:
    """Save new configuration with CAS validation, atomic replace, and backup.

    ``merge_stored`` (if given) maps the on-disk content to the final
    content to write. It runs on the same snapshot the revision check and
    the backup use, so redacted secrets are restored from exactly the
    revision the editor showed (config_service._restore_redacted_config_secrets)."""
    explicit = config_path is not None
    cfg = config_path or get_config_path()
    if not explicit and not (cfg.exists() and cfg.is_file()):
        # Never create a config file the editor could not read first: Beets
        # owns config.yaml, and Web Manager provisions it at startup.
        raise ConfigNotFoundError()
    valid, err_msg = validate_config_yaml(content)
    if not valid and merge_stored is None:
        raise ConfigValidationError(err_msg)

    # #324 F4: the revision check, backup and replace run under one lock, so a
    # concurrent Web Manager writer (another save, a revert, a plugin
    # provisioning edit) cannot change the file between check and replace.
    # The app is one process (waitress, threaded), so a process lock covers
    # every Web Manager writer; Beets itself does not write config.yaml.
    with CONFIG_WRITE_LOCK:
        current_data = get_config(cfg)
        if expected_revision and expected_revision.strip():
            if not revision_matches(expected_revision, current_data["content"]):
                raise ConfigConflictError()

        if merge_stored is not None:
            # First, so a placeholder it cannot restore gets its own line-naming
            # refusal rather than the YAML error it also causes (#896 QA N1).
            content = merge_stored(current_data["content"])
            if not valid:  # the submitted text's own error: placeholders, no secrets
                raise ConfigValidationError(err_msg)
            # The merged text holds real secrets; YAML errors quote the bad line,
            # so this error carries no parser detail.
            if not validate_config_yaml(content)[0]:
                raise ConfigValidationError("Invalid YAML after restoring redacted secrets")
        refuse_code_execution_edits(current_data["content"], content)

        cfg.parent.mkdir(parents=True, exist_ok=True)
        if cfg.exists() and cfg.is_file():
            _write_backups(cfg, current_data["content"])

        try:
            _replace_config_file(cfg, content)
        except Exception as exc:
            log.error("Failed to write configuration file %s: %s", cfg, exc)
            raise ConfigError("Failed to write configuration file.") from exc

    new_rev = compute_revision(content)
    return {
        "ok": True,
        "backed_up": True,
        "revision": new_rev,
    }


def revert_config(
    expected_revision: Optional[str] = None,
    config_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Revert configuration to the most recent backup."""
    cfg = config_path or get_config_path()
    bak = get_config_backup_path(cfg)

    if not bak.exists() or not bak.is_file():
        raise ConfigError("No configuration backup found to revert to.", error_code="CONFIG_NO_BACKUP", status_code=404)

    with CONFIG_WRITE_LOCK:
        current_data = get_config(cfg)
        if expected_revision and expected_revision.strip():
            if not revision_matches(expected_revision, current_data["content"]):
                raise ConfigConflictError()

        try:
            backup_content = bak.read_text(encoding="utf-8")
        except Exception as exc:
            log.error("Failed to read backup configuration %s: %s", bak, exc)
            raise ConfigError("Failed to read backup configuration.") from exc

        valid, err_msg = validate_config_yaml(backup_content)
        if not valid:
            # Surface only the curated base reason (if any); the composed
            # message is for the server log, not the client.
            raise ConfigValidationError(f"Backup configuration is invalid: {err_msg}", safe_reason=err_msg)
        refuse_code_execution_edits(current_data["content"], backup_content)

        try:
            _replace_config_file(cfg, backup_content)
        except Exception as exc:
            log.error("Failed to revert configuration %s: %s", cfg, exc)
            raise ConfigError("Failed to revert configuration.") from exc

    new_rev = compute_revision(backup_content)
    return {
        "ok": True,
        "revision": new_rev,
    }
