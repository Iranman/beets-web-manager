"""The Beets engine: Beets runs inside Web Manager (docs/adr/0006-embedded-beets.md).

The only module that loads Beets' configuration and plugins and constructs
``beets.library.Library``. ``BeetsAdapter`` dispatches to the
``beetsplug/webmanager`` handlers (and stock ``beetsplug.web`` reads) through an
in-process WSGI call: no socket, one request/response contract, one set of
refusal codes. There is no other engine.

Beets is imported lazily, inside ``EmbeddedBeets``, so modules (and tests) that
never touch the library never load it.

One writer per library: the engine holds an exclusive lock next to the
database for its lifetime, and before every write it checks that no separate
Beets server (the old two-container ``beets`` service) and no ``beet`` command
in this container is running. Any of those refuses writes; reads continue.
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import shutil
import socket
import stat
import tempfile
import threading
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger("beets.embedded")

PINNED_BEETS_VERSION = "2.14.1"  # keep equal to requirements.txt
_REQUIRED_PLUGINS = ("web", "webmanager")
# Settings of the removed two-container setup. Ignored; a warning names them.
LEGACY_SETTINGS = ("BEETS_ENGINE", "BEETS_WEB_URL", "BEETS_WEBMANAGER_API_KEY",
                   "BEETS_WEBMANAGER_API_KEY_FILE")
# Where the old `beets` Compose service answered (BEETS_WEB_URL wins if set).
OLD_BEETS_SERVICE_URL = "http://beets:8337"
LOCK_SUFFIX = ".webmanager.lock"
_PROBE_TTL = 30.0  # seconds a "separate Beets server" probe result is reused
# Plugins the image ships (beetsplug/webmanager, beetsplug/discpath.py). They
# are imported from here before Beets adds `pluginpath`, so a stale copy once
# provisioned into /config/beetsplug can never shadow them.
_BUNDLED_PLUGIN_DIR = os.path.normcase(os.path.realpath(os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "beetsplug")))
_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
#: Opening a fresh/isolated Beets library can fail transiently under heavy I/O
#: or fd pressure -- a new thread's SQLite connection may not open (the #652
#: hazard). This open is before the library lock is acquired, so a retry holds
#: nothing; a genuinely unopenable library still fails every attempt. Retrying
#: a one-off hiccup keeps it from wedging the engine (``_failed_status`` is
#: remembered until reset) and failing /health/ready for a healthy fresh
#: install (#680).
_LIBRARY_OPEN_ATTEMPTS = 3
_LIBRARY_OPEN_RETRY_SECONDS = 0.2


def _bundled_plugins() -> List[str]:
    return sorted(
        n[:-3] if n.endswith(".py") else n
        for n in os.listdir(_BUNDLED_PLUGIN_DIR)
        if (n.endswith(".py") and n != "__init__.py")
        or os.path.isfile(os.path.join(_BUNDLED_PLUGIN_DIR, n, "__init__.py"))
    )

# Curated starter config written on a fresh install (issue #603) when no Beets
# config exists yet. `directory`/`library` are filled with the SAME resolved
# values the in-memory fresh-install overlay above computes, so materialising
# the file changes nothing about how Beets runs -- it only makes the config
# visible and editable and clears the `config_missing` warning. The web and
# webmanager plugins are still forced in memory, so removing them here is safe.
_STARTER_CONFIG_TEMPLATE = """\
# Beets config created by Beets Web Manager at first setup.
# Edit freely -- Web Manager reads this file. It always runs the web + webmanager
# plugins (added in memory even if you remove them here). Keep secrets OUT of this
# file; the AcoustID API key is managed by Web Manager, not stored here.
{directory_line}
{library_line}

plugins:
  - musicbrainz   # Beets' metadata source: without it imports find no matches
  - web
  - webmanager
  - chroma        # AcoustID fingerprinting (needs fpcalc -- included in the image)
  - fetchart
  - embedart

# Untagged files get Beets' data_source penalty once two metadata sources
# (musicbrainz, chroma) load; it alone keeps a perfect MusicBrainz match from
# being a strong match. 0.0 lifts it for MusicBrainz candidates only.
musicbrainz:
  data_source_mismatch_penalty: 0.0

import:
  write: yes
  copy: yes
  resume: ask
  duplicate_action: skip

# Artist folder = "<MusicBrainz name> (<artist MBID>)" from $canonical_artist, never
# the tags' credit text (ADR 0008); album folder = "Album (YYYY) {{release group}}".
# Same templates as config.yaml.example.
paths:
  default: "$canonical_artist/$album (%left{{$year,4}})%if{{$mb_releasegroupid, {{$mb_releasegroupid$}}}}/$albumartist - $album - %right{{00$track,2}} - $title"
  singleton: "$canonical_artist/$album (%left{{$year,4}})%if{{$mb_releasegroupid, {{$mb_releasegroupid$}}}}/$artist - $album - %right{{00$track,2}} - $title ($disc)%if{{$mb_artistid,{{$mb_artistid$}}}}"
  comp: "$canonical_artist/$album (%left{{$year,4}})%if{{$mb_releasegroupid, {{$mb_releasegroupid$}}}}/$albumartist - $album - %right{{00$track,2}} - $title"
  albumtype_single: "$canonical_artist/%if{{$year,%left{{$year,4}} - }}$album [Single]/%right{{00$track,2}} - $title"
"""


def _write_new_file(target: str, body: str) -> None:
    """Create ``target`` O_EXCL and write ``body``. If the write fails, remove
    the short file, but only while it is still the one created here (same
    device and inode), never a file someone else put there (#892 security F4)."""
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    ours = os.fstat(fd)
    try:
        data = body.encode("utf-8")
        while data:
            data = data[os.write(fd, data):]
        os.fsync(fd)
    except BaseException:
        os.close(fd)  # first: Windows cannot unlink an open file
        try:
            # ponytail: lstat->unlink is not atomic; a swap in that window needs write
            # access to the config dir, which already allows replacing config.yaml.
            now = os.lstat(target)
            if (now.st_dev, now.st_ino) == (ours.st_dev, ours.st_ino):
                os.unlink(target)
        except OSError:
            pass
        raise
    os.close(fd)


def write_starter_config_if_missing() -> Optional[str]:
    """Write a curated starter ``config.yaml`` on a fresh install, only when no
    Beets config file exists yet. Returns the path written, or None if one was
    already present or the write failed (fail-safe: never raises, never
    overwrites). With the one-time ``migrate_artist_path_template`` (ADR 0008),
    the only places the app writes the user's config at startup; every other path
    treats it as read-only (docs/adr/0006-embedded-beets.md)."""
    tmp = None
    try:
        # Imports live inside the try so an (essentially impossible) import
        # failure fails safe like any other error here -- the docstring
        # promises this never raises -- rather than 500-ing first-run setup.
        import yaml
        from beets import config

        from backend.config_layers import music_root

        target = os.fsdecode(config.user_config_path())
        if os.path.isfile(target):
            log.debug("Beets config already exists at %s; leaving it untouched", target)
            return None
        directory = music_root()
        library = os.path.join(os.fsdecode(config.config_dir()), "musiclibrary.blb")
        # safe_dump quotes each value exactly as the YAML beets reads it back.
        body = _STARTER_CONFIG_TEMPLATE.format(
            directory_line=yaml.safe_dump({"directory": directory}, allow_unicode=True).strip(),
            library_line=yaml.safe_dump({"library": library}, allow_unicode=True).strip(),
        )
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        # mkstemp gives an unpredictable name created O_EXCL, so a symlink
        # pre-planted at the temp path can't be followed to truncate the
        # library or a media file. The never-overwrite guard on `target`
        # (isfile -> return) above is unchanged.
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(target) or ".", prefix=".config.", suffix=".tmp")
        try:
            handle = os.fdopen(fd, "w", encoding="utf-8")
        except Exception:
            # fdopen did not take ownership of the raw fd, so close it here to
            # avoid leaking it; mkstemp already created the file.
            os.close(fd)
            raise
        with handle as f:
            # fchmod the open fd (not the pathname) before close: no post-close
            # window, and no chance of chmod-ing a name swapped underneath us.
            # AttributeError covers platforms without os.fchmod (best-effort).
            try:
                os.fchmod(f.fileno(), 0o644)
            except (OSError, AttributeError):
                pass
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        # Publish without clobbering (#892 review 5): link() fails with
        # FileExistsError if a config.yaml appeared after the isfile() check
        # above (the user, or a second worker), where replace() would have
        # overwritten it. Complete content either way, never a partial file.
        try:
            try:
                os.link(tmp, target)
            except FileExistsError:
                raise
            except OSError:
                # A mount without hard links: create the file O_EXCL instead
                # (still never replaces one).
                _write_new_file(target, body)
        except FileExistsError:
            log.info("A Beets config appeared at %s while the starter was written; keeping it", target)
            return None
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
            tmp = None
        log.info("Wrote a starter Beets config at %s (first setup); edit it freely", target)
        return target
    except Exception:
        # Fail-safe: a config the app couldn't write must never block startup.
        # Beets keeps running from the in-memory defaults as before.
        log.warning("Could not write a starter Beets config; continuing on defaults", exc_info=True)
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass
        return None


#: ADR 0008. The artist component every earlier shipped template used (credit
#: text + the first credited MBID), and its replacement.
LEGACY_ARTIST_COMPONENT = "$albumartist%if{$mb_albumartistid, ($mb_albumartistid),}"
CANONICAL_ARTIST_COMPONENT = "$canonical_artist"
PATH_MIGRATION_STATE = "beets_path_migration.json"
_PATH_ENTRY_RE = re.compile(r"^(?P<head>[ \t]+(?P<key>[^\s#].*?):[ \t]+(?P<q>[\"']?))(?P<value>.*)$")


def _rewrite_paths_block(text: str) -> Tuple[str, List[str]]:
    """``text`` with each ``paths:`` entry that starts with the legacy artist
    component rewritten to ``$canonical_artist``; every other byte unchanged."""
    lines = text.splitlines(keepends=True)
    in_paths, rewritten = False, []
    for i, line in enumerate(lines):
        body = line.rstrip("\r\n")
        if body[:1] not in ("", " ", "\t", "#"):
            in_paths = body.split("#", 1)[0].strip() == "paths:"
            continue
        m = _PATH_ENTRY_RE.match(body) if in_paths else None
        if m and m.group("value").startswith(LEGACY_ARTIST_COMPONENT + "/"):
            head = m.group("head")
            lines[i] = head + CANONICAL_ARTIST_COMPONENT + line[len(head) + len(LEGACY_ARTIST_COMPONENT):]
            rewritten.append(m.group("key").strip().strip("\"'"))
    return "".join(lines), rewritten


def migrate_artist_path_template(config_path: str, state_dir: Optional[str] = None) -> Dict[str, Any]:
    """One-time, idempotent rewrite of the old shipped artist folder component
    in Beets' ``config.yaml`` (ADR 0008).

    Only a ``paths:`` entry that starts with exactly ``LEGACY_ARTIST_COMPONENT/``
    changes, and only that component: the album and track parts, every other
    setting, comments and formatting stay byte-identical. A custom template is
    never touched (the self-test names it instead). The file is backed up first
    (``config.yaml.bak-canonical-artist-<timestamp>``, mode 0600: it may hold
    tokens), the result must parse to the same YAML apart from those entries,
    and the outcome is recorded in ``WEB_MANAGER_DATA_DIR/beets_path_migration.json``.
    Once recorded it never runs again, so a template the user sets back later
    is respected. Never raises."""
    import json
    from pathlib import Path
    state_dir = state_dir or os.environ.get("WEB_MANAGER_DATA_DIR") or ""
    state = Path(state_dir) / PATH_MIGRATION_STATE if state_dir else None
    try:
        if state is None:  # nowhere to record it, so it would re-run on every start: leave config.yaml alone
            return {"rewritten": [], "ran": False, "skipped": "no_state_dir"}
        if state.is_file():
            return {**json.loads(state.read_text(encoding="utf-8")), "ran": False}
        if not os.path.isfile(config_path):
            return {"rewritten": [], "ran": False}
        if os.path.islink(config_path):  # never write through a link; the self-test names the template
            return {"rewritten": [], "ran": False, "skipped": "symlink"}
        with open(config_path, encoding="utf-8", newline="") as fh:
            text = fh.read()
        new_text, rewritten = _rewrite_paths_block(text)
        report: Dict[str, Any] = {"version": 1, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                                  "rewritten": rewritten, "backup": ""}
        if rewritten:
            import yaml
            from backend.config_layers import create_private_file, replace_private_file
            before, after = yaml.safe_load(text), yaml.safe_load(new_text)
            for key in rewritten:
                old = before["paths"][key]
                before["paths"][key] = CANONICAL_ARTIST_COMPONENT + old[len(LEGACY_ARTIST_COMPONENT):]
            if before != after:  # a layout this line editor misread: change nothing
                log.warning("Beets path template migration skipped: the rewrite changed more than paths")
                return {"rewritten": [], "ran": False, "error": "verify_failed"}
            mode = stat.S_IMODE(os.stat(config_path).st_mode)
            name = os.path.basename(config_path)
            # A rewrite that failed on an earlier start left a backup of this same
            # text: reuse it instead of adding another one on every start.
            backup = next((p for p in sorted(Path(config_path).parent.glob(f"{name}.bak-canonical-artist-*"))
                           if p.is_file() and p.read_bytes() == text.encode("utf-8")), None)
            if backup is None:
                backup = create_private_file(
                    Path(config_path).with_name(f"{name}.bak-canonical-artist-{time.strftime('%Y%m%d-%H%M%S')}"),
                    text, unique=True)
            replace_private_file(Path(config_path), new_text)
            try:
                os.chmod(config_path, mode)
            except OSError as ex:  # the rewrite stands; record it either way
                log.warning("Beets config %s: could not restore mode %o (%s)", config_path, mode, type(ex).__name__)
            report["backup"] = backup.name
            log.warning("Beets config %s: the artist folder of path format(s) %s now uses $canonical_artist "
                        "(backup: %s)", config_path, ", ".join(rewritten), backup.name)
        from backend.json_state import atomic_write_json
        atomic_write_json(state, report)
        return {**report, "ran": True}
    except Exception as ex:
        log.warning("Beets path template migration skipped (%s)", type(ex).__name__)
        return {"rewritten": [], "ran": False, "error": type(ex).__name__}


def legacy_artist_path_formats(path_formats: List[Tuple[str, str]]) -> List[str]:
    """Path format keys whose artist folder is built from tag text instead of
    ``$canonical_artist`` (their first path component names an artist field)."""
    return [key for key, fmt in path_formats
            if CANONICAL_ARTIST_COMPONENT not in fmt and "artist" in fmt.split("/", 1)[0]]


_init_lock = threading.Lock()
_engine: Optional["EmbeddedBeets"] = None
#: Beets' config sources before an engine first read the user's config.yaml;
#: reset() restores them so a test's config cannot leak into the next test.
_config_sources_before: Optional[list] = None
_failed_status: Optional[Dict[str, Any]] = None
_lock_fd: Optional[int] = None
_probe_cache: Dict[str, Any] = {"at": None, "url": ""}


class EmbeddedBeetsUnavailable(Exception):
    """The engine could not start, or writes are refused; ``status`` says why."""

    def __init__(self, status: Dict[str, Any]):
        failed = [c for c in status.get("checks", []) if c["severity"] == "error" and not c["ok"]]
        super().__init__(failed[0]["message"] if failed else "Beets is unavailable")
        self.status = status


def _check(checks: List[Dict[str, Any]], code: str, ok: bool, message: str, severity: str = "error") -> bool:
    checks.append({"code": code, "ok": bool(ok), "severity": severity, "message": "" if ok else message})
    return bool(ok)


def _summary(checks: List[Dict[str, Any]], **extra: Any) -> Dict[str, Any]:
    ok = all(c["ok"] for c in checks if c["severity"] == "error")
    return {"engine": "embedded", "ok": ok, "checks": checks, **extra}


def _release_lock_on_failed_exit(lib) -> None:
    """Beets' ``Transaction.__exit__`` releases ``_db_lock`` only after the
    root transaction's commit succeeds. If that commit (or reopening the
    thread's connection for it) raises -- e.g. a new thread whose SQLite
    connection cannot be opened -- the lock stays held with no owner and
    every later library call blocks forever (#652).

    The override mirrors beets 2.14.1 ``beets/dbcore/db.py``
    ``Transaction.__exit__`` (lines 940-967) with one change: the root commit
    is wrapped in ``try/finally`` so the lock is released exactly once, by the
    thread that owns it. Releasing from an outer ``except`` instead would also
    fire on the ``DBCustomFunctionError`` raised *after* a successful
    release, freeing another thread's lock. Re-check on every Beets bump."""
    import sqlite3

    from beets.dbcore.db import DBCustomFunctionError, Transaction

    class _Transaction(Transaction):
        def __exit__(self, exc_type, exc_value, traceback):
            self.db.revision += self._mutated
            with self.db._tx_stack() as stack:
                assert stack.pop() is self
                empty = not stack
            if empty:
                try:
                    self.db._connection().commit()
                    self._mutated = False
                finally:
                    self.db._db_lock.release()
            if (
                isinstance(exc_value, sqlite3.OperationalError)
                and exc_value.args[0] == "user-defined function raised exception"
            ):
                raise DBCustomFunctionError()
            return None

    lib.transaction = lambda: _Transaction(lib)


class EmbeddedBeets:
    """One Beets runtime per process: config, plugins, Library, WSGI app."""

    def __init__(self) -> None:
        checks: List[Dict[str, Any]] = []
        self.status: Dict[str, Any] = {}
        import beets
        from beets import config, plugins
        from beets.library import Library

        version = getattr(beets, "__version__", "unknown")
        # Before the library is opened: another Beets version could migrate its schema.
        if not _check(checks, "beets_version_mismatch", version == PINNED_BEETS_VERSION,
                      f"Beets {version} is installed but Web Manager is built and tested against "
                      f"{PINNED_BEETS_VERSION}, so the library was not opened. Use the published "
                      f"image, or install beets=={PINNED_BEETS_VERSION}."):
            self.status = _summary(checks, beets_version=version)
            raise EmbeddedBeetsUnavailable(self.status)
        legacy = [k for k in LEGACY_SETTINGS if (os.environ.get(k) or "").strip()]
        _check(checks, "legacy_settings_ignored", not legacy,
               f"{', '.join(legacy)} {'is' if len(legacy) == 1 else 'are'} left over from the "
               "two-container setup and ignored: Beets runs inside Web Manager. Remove "
               f"{'it' if len(legacy) == 1 else 'them'} from your Compose file, and remove the old "
               "`beets` service (docs/INSTALLATION.md).", severity="warning")

        config_path = ""
        try:
            config_path = os.fsdecode(config.user_config_path())
            self.path_migration = migrate_artist_path_template(config_path)  # ADR 0008, before Beets reads it
            global _config_sources_before
            if _config_sources_before is None:
                _config_sources_before = [list(config.sources), getattr(config, "_materialized", True)]
            config.read(user=True, defaults=True)
            if not os.path.isfile(config_path):
                # Fresh install: the layout the stock Beets container created
                # (library in /config, music in MUSIC_ROOT), in memory only.
                from backend.config_layers import music_root
                config["library"].set(os.path.join(os.fsdecode(config.config_dir()), "musiclibrary.blb"))
                config["directory"].set(music_root())
            dbpath = os.fsdecode(config["library"].as_filename())
            directory = os.fsdecode(config["directory"].as_filename())
            configured = list(config["plugins"].as_str_seq())
            # #892 review 2: an unreadable `disabled_plugins` (e.g. `true`) used to
            # raise below, outside this guard, and fail the whole engine. Read it
            # here; when it is not a list or string, keep the library open and
            # load only the required plugins (fail closed: never guess which of
            # the listed plugins the user meant to switch off).
            import confuse
            try:  # older configs have no `disabled_plugins` default at all
                disabled_raw = config["disabled_plugins"].get()
            except confuse.NotFoundError:
                disabled_raw = []
            disabled_invalid = disabled_raw is not None and not isinstance(disabled_raw, (str, list))
            if disabled_invalid:
                # + musicbrainz: Beets force-enables it for the deprecated
                # `musicbrainz.enabled: yes` (#892 QA R6).
                disabled = list(configured) + ["musicbrainz"]
            else:
                disabled = (disabled_raw.split() if isinstance(disabled_raw, str)
                            else [str(p) for p in disabled_raw or []])
        except Exception as ex:  # confuse.ConfigError and YAML errors
            # The raw exception text can carry config-file contents/paths; keep
            # it server-side and return only the bounded type name (SEC-007).
            log.exception("Beets config could not be read")
            _check(checks, "config_invalid", False,
                   f"Beets config {config_path or '(BEETSDIR/config.yaml)'} could not be read: "
                   f"{type(ex).__name__}. Fix the file and restart Web Manager (see the log for detail).")
            self.status = _summary(checks, beets_version=version)
            raise EmbeddedBeetsUnavailable(self.status)
        from backend.beets_plugins import disabled_plugins_list_advice
        try:  # `include:` hides the effective plugin list from Settings' check (#892 security F1)
            has_include = bool(config["include"].exists())
        except Exception:
            has_include = True  # unknown: point to the server
        _check(checks, "config_invalid", not disabled_invalid,
               f"`disabled_plugins:` in Beets config {config_path} is not a list of plugin names, so "
               "only Web Manager's required plugins were loaded. "
               + ("Make it a list of plugin names in config.yaml on the server (it has `include:`)"
                  if has_include else
                  "Make it a list (" + disabled_plugins_list_advice(configured) + ") in Settings › "
                  "config.yaml or on the server")
               + ", then restart Web Manager.",
               severity="warning" if disabled_invalid else "error")
        _check(checks, "config_missing", os.path.isfile(config_path),
               f"No Beets config at {config_path}; Beets defaults are in use, with the library "
               "at musiclibrary.blb beside it and MUSIC_ROOT as the music folder. If you have a "
               "Beets setup, mount its /config folder (with config.yaml) there.", severity="warning")

        # In-memory overlays only; the file itself is only touched by the one-time
        # migrate_artist_path_template above.
        # web and webmanager are required, so `disabled_plugins` cannot remove them.
        config["plugins"].set(configured + [p for p in _REQUIRED_PLUGINS if p not in configured])
        config["disabled_plugins"].set([p for p in disabled if p not in _REQUIRED_PLUGINS])
        config["web"]["include_paths"].set(True)

        # Import the image's own plugins BEFORE Beets extends beetsplug.__path__
        # with `pluginpath`. Fail closed if one resolves anywhere else: running
        # foreign operations code in this process is never acceptable.
        import importlib
        for name in _bundled_plugins():
            mod = importlib.import_module(f"beetsplug.{name}")
            where = os.path.normcase(os.path.realpath(mod.__file__))
            if not _check(checks, "operations_shadowed", where.startswith(_BUNDLED_PLUGIN_DIR + os.sep),
                          f"Beets plugin {name!r} was loaded from {where}, not from the Web Manager "
                          "image. Remove that copy from Beets' pluginpath and restart."):
                self.status = _summary(checks, beets_version=version)
                raise EmbeddedBeetsUnavailable(self.status)

        plugins.load_plugins()
        loaded = sorted({p.name for p in plugins.find_plugins()})
        disabled = set(config["disabled_plugins"].as_str_seq())
        failed = sorted((set(config["plugins"].as_str_seq()) - disabled - set(loaded))
                        | (set(_REQUIRED_PLUGINS) - set(loaded)))
        _check(checks, "plugins_failed", not failed,
               f"Beets plugin(s) {', '.join(failed)} failed to load (see the log for the import "
               "error). Check the names in config.yaml `plugins:`; a plugin with extra Python "
               "dependencies needs them in the image.")
        # Since Beets 2.4 MusicBrainz is a plugin. Without it Beets has no
        # metadata source for Web Manager's canonical identity
        # (mb_releasegroupid), so every import finds no candidate (WB-01
        # Q1b-D01). A warning, not an error: the library still opens and
        # browses. Never added in memory: the user's `plugins:` list is theirs.
        mb_fix = ""
        if "musicbrainz" not in loaded:
            from backend.beets_plugins import musicbrainz_fix
            try:
                mb_enabled = config["musicbrainz"].flatten().get("enabled")
            except Exception:
                mb_enabled = None
            mb_fix = musicbrainz_fix("musicbrainz" in configured, disabled_raw if disabled_invalid else disabled,
                                     mb_enabled, listed_plugins=configured, has_include=has_include)
        _check(checks, "musicbrainz_not_loaded", "musicbrainz" in loaded,
               "The musicbrainz plugin is not loaded, so Beets has no metadata source and "
               "imports cannot find matches. " + mb_fix, severity="warning")

        # ADR 0008: a template that names the artist folder from tag text makes a
        # folder per credit. The user's template is theirs: say so, never rewrite it.
        try:
            path_formats = [(str(k), v.as_str()) for k, v in config["paths"].items()]
        except Exception:
            path_formats = []
        legacy_paths = legacy_artist_path_formats(path_formats)
        _check(checks, "artist_path_template_custom", not legacy_paths,
               f"Beets' path format(s) {', '.join(legacy_paths)} name the artist folder from the tags' "
               "artist text, so each credit (\"A feat. B\", \"A & C\") gets its own folder. To keep one "
               "verified folder per artist, start them with $canonical_artist/ in config.yaml "
               "(docs/CONFIGURATION.md, \"Artist folders\"). Web Manager does not change a custom template"
               + {"symlink": ", and did not migrate config.yaml because it is a symbolic link.",
                  "no_state_dir": ", and did not migrate config.yaml because WEB_MANAGER_DATA_DIR is not set.",
                  }.get((getattr(self, "path_migration", None) or {}).get("skipped"), "."),
               severity="warning")

        existed = os.path.isfile(dbpath)
        lib = None
        for attempt in range(1, _LIBRARY_OPEN_ATTEMPTS + 1):
            try:
                lib = Library(dbpath, directory)
                _release_lock_on_failed_exit(lib)
                lib.get_item(0)  # opens the connection, as `beet` does
                break
            except Exception as ex:
                # A transient open (I/O or fd pressure, a new thread's SQLite
                # connection) is retried before the self-test gives up (#680);
                # this is before the library lock, so no lock is held across a
                # retry. The last failure is reported as library_open_failed.
                lib = None  # drop the half-open handle; its lock is released on
                #             the failed transaction's exit (_release_lock...).
                if attempt >= _LIBRARY_OPEN_ATTEMPTS:
                    # Raw exception text can leak internal paths/details into the
                    # /api/health/detail response; log it, return the type only (SEC-007).
                    log.exception("Beets library could not be opened")
                    _check(checks, "library_open_failed", False,
                           f"Beets library {dbpath} could not be opened: {type(ex).__name__}. "
                           "Check the /config mount and its permissions for PUID/PGID (see the log for detail).")
                    self.status = _summary(checks, beets_version=version, loaded_plugins=loaded)
                    raise EmbeddedBeetsUnavailable(self.status)
                log.warning("Beets library open attempt %d/%d failed (%s); retrying",
                            attempt, _LIBRARY_OPEN_ATTEMPTS, type(ex).__name__)
                time.sleep(_LIBRARY_OPEN_RETRY_SECONDS)
        _check(checks, "library_open_failed", True, "")
        _check(checks, "library_created", existed,
               f"No library existed at {dbpath}, so an empty one was created. If you expected "
               "your existing library, mount the Beets /config folder that holds musiclibrary.blb.",
               severity="warning")
        _check(checks, "library_dir_missing", os.path.isdir(directory),
               f"Beets library directory {directory} does not exist. Mount your music folder "
               "there (normally /music).")
        _check(checks, "library_dir_not_writable", os.access(directory, os.W_OK),
               f"Beets library directory {directory} is not writable by this process. Beets "
               "runs inside Web Manager: mount the music folder read-write (not :ro).")
        _check(checks, "library_db_not_writable",
               os.access(os.path.dirname(os.path.abspath(dbpath)), os.W_OK)
               and (not os.path.exists(dbpath) or os.access(dbpath, os.W_OK)),
               f"Beets library {dbpath} (or its folder, needed for SQLite's journal) is not "
               "writable by this process. Fix the ownership for PUID/PGID.")
        from backend.config_layers import music_root
        music = music_root()
        _check(checks, "library_dir_mismatch",
               os.path.realpath(music) == os.path.realpath(directory),
               f"Beets' `directory:` is {directory} but Web Manager's MUSIC_ROOT is {music}. "
               "They must name the same folder, and Web Manager changes neither: fix "
               "`directory:` in config.yaml or MUSIC_ROOT (and its mount), then restart.")
        holder = _acquire_library_lock(dbpath)
        _check(checks, "library_locked", holder is None,
               f"Another Web Manager ({holder}) has the library {dbpath} open. Only one may "
               "run against a library: stop the other one, then restart this one.")

        chroma = "chroma" in loaded
        _check(checks, "fpcalc_missing", bool(shutil.which("fpcalc")),
               "fpcalc (Chromaprint) is not on PATH; AcoustID fingerprinting is off. "
               "The published image includes it.", severity="error" if chroma else "warning")
        _check(checks, "ffmpeg_missing", bool(shutil.which("ffmpeg")),
               "ffmpeg is not on PATH; some Beets plugins and audio checks need it.",
               severity="warning")

        from beetsplug.web import app as web_app
        self._key = secrets.token_hex(32)  # never leaves this process
        # beetsplug.web.app is a module-global Flask app whose config (and the
        # webmanager auth key) are process-wide: anything else in this process
        # that imports it can overwrite config["lib"] with its own Library.
        # The engine owns these, so it re-asserts them before every dispatch
        # (see _bind / call); otherwise a stale/closed Library left in the
        # global config would be used, and a transaction on a closed
        # connection strands Beets' per-database lock forever (a hang, not an
        # error). In production nothing else touches the global, so this is a
        # no-op; it matters when other code (e.g. the test suite) shares it.
        self._web_config = {
            "lib": lib,
            "INCLUDE_PATHS": True,
            "READONLY": True,  # stock web's write routes are never used
            "JSONIFY_PRETTYPRINT_REGULAR": False,
        }

        self.lib = lib
        self.app = web_app
        self._bind()
        plugins.send("library_opened", lib=lib)
        self.status = _summary(checks, beets_version=version, loaded_plugins=loaded,
                               library_path=dbpath, library_directory=directory,
                               path_formats=[list(p) for p in path_formats],
                               path_migration={k: self.path_migration.get(k) for k in ("rewritten", "backup", "at")})
        for c in checks + second_writers():
            if not c["ok"]:
                (log.error if c["severity"] == "error" else log.warning)("Beets self-test %s: %s", c["code"], c["message"])

    def _bind(self) -> None:
        """Re-assert this engine's Library, web config and auth key onto the
        process-global beets web app, so a dispatch always runs against this
        engine's own (open) Library even if other code overwrote the global."""
        from beetsplug.webmanager import auth as ops_auth
        self.app.config.update(self._web_config)
        ops_auth.set_api_key(self._key)

    def current_status(self) -> Dict[str, Any]:
        """The startup self-test plus the live second-writer checks."""
        live = second_writers()
        if not live:
            return self.status
        return {**self.status, **_summary(self.status["checks"] + live)}

    def call(self, method: str, path: str, *, params: Optional[Dict[str, Any]] = None,
             json_data: Any = None, headers: Optional[Dict[str, str]] = None, stream: bool = False):
        """One in-process request; returns the Werkzeug response. Writes are
        refused while any error-level check fails or another writer runs;
        reads continue."""
        if method.upper() not in _READ_METHODS:
            st = self.current_status()
            if not st["ok"]:
                raise EmbeddedBeetsUnavailable(st)
        self._bind()  # the global app's lib/key may have been overwritten since the last call
        hdrs = dict(headers or {})
        if path.startswith("/webmanager"):
            hdrs.setdefault("Authorization", f"Bearer {self._key}")
        query = {k: v for k, v in (params or {}).items() if v is not None}
        client = self.app.test_client()
        return client.open(path, method=method, query_string=query, json=json_data,
                           headers=hdrs, buffered=not stream)


def _acquire_library_lock(dbpath: str) -> Optional[str]:
    """Hold an exclusive lock next to the library for this process' lifetime.
    Returns None when this process holds it (or locking is unavailable on this
    platform), else a short description of who/what holds it. Fail safe: a lock
    that cannot be proven free refuses writes, it is never read as "free".
    ponytail: flock is advisory and only as good as the filesystem's locking
    (NFS/SMB may not honour it); the live checks below cover the old service."""
    global _lock_fd
    if _lock_fd is not None:
        return None
    try:
        import fcntl
    except ImportError:  # Windows development checkouts: no flock available
        return None
    lockpath = dbpath + LOCK_SUFFIX
    # O_NOFOLLOW: the lock path is predictable and sits in the mounted /config
    # dir, so a planted symlink must never be followed and then truncated
    # (#183 S-4 applies here too). fstat confirms a regular file before the
    # ftruncate/write below.
    try:
        fd = os.open(lockpath, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError:
        # A symlink (ELOOP), a special file, or an unopenable lock file (e.g.
        # EACCES on one owned by another user): refuse, never assume it is free.
        return f"an unusable lock file next to {os.path.basename(dbpath)}"
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return f"an unusable lock file next to {os.path.basename(dbpath)}"
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        try:
            holder = os.read(fd, 200).decode("utf-8", "replace").strip() or "unknown"
        finally:
            os.close(fd)
        return holder
    os.ftruncate(fd, 0)
    os.write(fd, f"host {socket.gethostname()}, pid {os.getpid()}".encode())
    _lock_fd = fd
    return None


def _own_addresses() -> set:
    addrs = {"127.0.0.1", "::1"}
    try:
        addrs |= {a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None)}
    except OSError:
        pass
    return addrs


def _separate_beets_address() -> str:
    """``host:port`` of a separate Beets server that is listening, or "".

    Where the old two-container setup reached Beets (BEETS_WEB_URL, default
    ``http://beets:8337``). Only a TCP connect, no request: Docker's DNS
    resolves a service name only while that container runs, so a listener
    there is the old ``beets`` service. This container's own addresses are
    skipped (a Web Manager service that is itself named ``beets``).
    """
    raw = (os.environ.get("BEETS_WEB_URL") or "").strip() or OLD_BEETS_SERVICE_URL
    try:
        u = urllib.parse.urlsplit(raw)
        host, port = u.hostname, u.port or (443 if u.scheme == "https" else 80)
        if not host:
            return ""
        own = _own_addresses()
        for family, kind, proto, _, addr in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
            if addr[0] in own:
                continue
            with socket.socket(family, kind, proto) as sock:
                sock.settimeout(2)
                if sock.connect_ex(addr) == 0:
                    return f"{host}:{port}"
    except (OSError, ValueError):  # no such host, or an unparseable URL
        pass
    return ""


# `beet` subcommands that only read the library; anything else may write it.
_READ_ONLY_BEET_COMMANDS = frozenset({"ls", "list", "stats", "version", "info", "fields", "config", "help"})
_BEET_VALUE_OPTIONS = frozenset({"-c", "--config", "-l", "--library", "-d", "--directory", "-p", "--plugins"})


def _beet_subcommand(argv: List[str]) -> Optional[str]:
    """The subcommand of a `beet`/`python -m beets` command line, "" for none,
    or None when ``argv`` is not a Beets command."""
    if argv[:1] and os.path.basename(argv[0]) == "beet":
        rest = argv[1:]
    elif argv[1:3] == ["-m", "beets"]:
        rest = argv[3:]
    elif argv[1:2] and os.path.basename(argv[1]) == "beet":  # `python /usr/bin/beet ...`
        rest = argv[2:]
    else:
        return None
    skip = False
    for arg in rest:
        if skip:
            skip = False
        elif arg in _BEET_VALUE_OPTIONS:
            skip = True
        elif not arg.startswith("-"):
            return arg
    return ""


def _beet_commands(proc: str = "/proc") -> List[int]:
    """PIDs of `beet` commands in this container that may write the library
    (Linux /proc; a read-only subcommand such as `beet ls` is not counted)."""
    pids: List[int] = []
    try:
        entries = os.listdir(proc)
    except OSError:
        return pids
    for pid in entries:
        if not pid.isdigit() or int(pid) == os.getpid():
            continue
        try:
            with open(os.path.join(proc, pid, "cmdline"), "rb") as f:
                argv = [a.decode("utf-8", "replace") for a in f.read().split(b"\0") if a]
        except OSError:
            continue
        sub = _beet_subcommand(argv)
        if sub is not None and sub not in _READ_ONLY_BEET_COMMANDS:
            pids.append(int(pid))
    return sorted(pids)


def second_writers() -> List[Dict[str, Any]]:
    """Failing checks for other writers running now (empty when none).
    The network probe result is reused for ``_PROBE_TTL`` seconds."""
    now = time.monotonic()
    if _probe_cache["at"] is None or now - _probe_cache["at"] > _PROBE_TTL:
        _probe_cache.update(at=now, url=_separate_beets_address())
    checks: List[Dict[str, Any]] = []
    if _probe_cache["url"]:
        _check(checks, "separate_beets_running", False,
               f"A separate Beets server is listening at {_probe_cache['url']} (the old `beets` "
               "container?). Beets runs inside Web Manager and two programs must never write "
               "one library, so library changes are refused. Stop and remove the `beets` "
               "service from your Compose file (docs/INSTALLATION.md); changes resume within a "
               "minute after it stops.")
    pids = _beet_commands()
    if pids:
        _check(checks, "beet_command_running", False,
               f"A `beet` command that can change the library (pid {', '.join(map(str, pids))}) is "
               "running in this container, so Web Manager's library changes are refused until it "
               "finishes. While Web Manager runs, use only read-only `beet` commands (ls, stats, "
               "info, version).")
    return checks


def engine() -> EmbeddedBeets:
    """The process' engine, started on first use. A failed start is
    remembered (the self-test says why) until ``reset()``."""
    global _engine, _failed_status
    if _engine is not None:
        return _engine
    with _init_lock:
        if _engine is None:
            if _failed_status is not None:
                raise EmbeddedBeetsUnavailable(_failed_status)
            try:
                _engine = EmbeddedBeets()
            except EmbeddedBeetsUnavailable as ex:
                _failed_status = ex.status
                raise
            except Exception as ex:
                log.exception("Beets failed to start")
                checks: List[Dict[str, Any]] = []
                _check(checks, "engine_start_failed", False,
                       f"Beets could not start inside Web Manager: {type(ex).__name__}. See the log.")
                _failed_status = _summary(checks)
                raise EmbeddedBeetsUnavailable(_failed_status) from ex
    return _engine


def status() -> Dict[str, Any]:
    """The self-test with the live second-writer checks (starts the engine
    if needed); never raises."""
    try:
        return engine().current_status()
    except EmbeddedBeetsUnavailable as ex:
        return ex.status


def public_status() -> Dict[str, Any]:
    """For the unauthenticated /api/health: codes only, no paths or messages."""
    st = status()
    return {"engine": st["engine"], "ok": st["ok"],
            "codes": [c["code"] for c in st.get("checks", []) if not c["ok"]]}


def reset() -> None:
    """Forget the engine (tests; a restart does the same in production)."""
    global _engine, _failed_status, _lock_fd, _config_sources_before
    with _init_lock:
        _engine = None
        if _config_sources_before is not None:
            from beets import config
            config.sources[:], materialized = _config_sources_before
            if hasattr(config, "_materialized"):
                config._materialized = materialized
            _config_sources_before = None
        _failed_status = None
        _probe_cache.update(at=None, url="")
        if _lock_fd is not None:
            os.close(_lock_fd)  # closing the descriptor releases the lock
            _lock_fd = None
