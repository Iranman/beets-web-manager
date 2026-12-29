"""Configuration layer model for Beets Web Manager.

Every variable the product knows about belongs to exactly one layer. The
layer decides who may set it, whether the app may read it, and whether the
Settings page may save it:

``host``
    Docker Compose interpolation only (bind-mount sources, image tag, the
    published port's bind address). These are paths/values on the *host*;
    they mean nothing inside a container and application code must never
    read them. Shown read-only on the System page, for reference.
``deployment``
    Set in the Compose ``environment:`` block and read by the container
    (PUID/PGID/TZ/WEBCONTROL_PORT). Every shipped Compose file pins them, so
    a value saved from the Settings page could never take effect; they are
    read-only in the app and changing them means editing Compose and
    recreating the container.
``container``
    Absolute paths inside the Web Manager container (MUSIC_ROOT,
    DOWNLOADS_ROOT, BEETS_CONFIG, ...). They must match the Compose mount
    targets, so they also belong to the Compose ``environment:`` block, not
    to saved application settings.
``app`` / ``secret``
    Application settings and credentials. These are the only keys the
    Settings page may save to ``/web-manager-data/.env`` and the only keys
    the boot loader copies from that file into the process environment.
``dead``
    Names the app used to expose but never reads. Never loaded; removed from
    the saved settings file by the one-time migration.
``environment``
    Advanced tunables and legacy aliases read only from the process
    environment. Never saved or loaded from the settings file, but a value
    found there is left alone, like an unknown key. The Settings API keeps
    reporting them as ``unknown`` (``reported_layer``).

This module is a leaf: it imports nothing from ``backend`` so the lowest
layer (``backend.app_runtime``) can use it during environment boot.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
import unicodedata
import urllib.parse
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

log = logging.getLogger("beets.config_layers")

LAYER_HOST = "host"
LAYER_DEPLOYMENT = "deployment"
LAYER_CONTAINER = "container"
LAYER_APP = "app"
LAYER_SECRET = "secret"
LAYER_DEAD = "dead"
LAYER_ENV_ONLY = "environment"
LAYER_UNKNOWN = "unknown"

# Restart semantics for a change to a variable.
APPLY_LIVE = "live"          # takes effect for the running process
APPLY_RESTART = "restart"    # needs a Web Manager restart (read at import time)
APPLY_DEPLOY = "deploy"      # needs a Compose edit and container recreation

# Compose interpolation only. Application code must never read these.
HOST_KEYS = frozenset({
    "MUSIC_PATH",
    "DOWNLOADS_PATH",
    "BEETS_CONFIG_PATH",
    "WEB_MANAGER_DATA_PATH",
    "BEETS_WEB_MANAGER_DATA_PATH",
    "BEETS_WEB_MANAGER_VERSION",
    "BEETS_WEB_BIND_ADDRESS",
})

# Operator-only: they run commands, name files the app reads or moves files
# into, or control a security boundary. A web session must never be able to
# change them (an XSS or a stolen session would otherwise widen its own
# reach), so they are set only in the Compose/Docker environment. A value
# saved by an earlier release is removed by the settings migration.
OPERATOR_KEYS = frozenset({
    "BEETS_OUTBOUND_ALLOWLIST",          # outbound network boundary (SSRF)
    "BEETS_ENGINE",                      # retired (Beets is embedded); a saved value is still removed
    "BEETS_WEB_AUTH_DISABLED",           # turns authentication off
    "BEETS_TRUSTED_PROXIES",             # whose X-Forwarded-For is believed
    "BEETS_WEB_SESSION_COOKIE_SECURE",   # session cookie transport security
    "BEETS_AUTH_RATE_LIMIT",             # login brute-force limits
    "BEETS_AUTH_RATE_WINDOW",
    "BEETS_AUTH_ACCOUNT_RATE_LIMIT",
    "BEETS_AUTH_ACCOUNT_RATE_WINDOW",
    "SPOTIFLAC_CMD",                     # command line that is executed
    "YTDLP_JS_RUNTIMES",                 # may name an executable path (node:/path)
    "YTDLP_REMOTE_COMPONENTS",           # lets yt-dlp fetch and run remote solver code
    "YTDLP_COOKIE_FILE",                 # credential file path read by yt-dlp
    "YTDLP_NETRC_FILE",                  # credential file path read by yt-dlp
    "YTDLP_ALLOW_BROWSER_COOKIES",       # lets yt-dlp read browser credential stores
    "SLSKD_API_KEY_FILE",                # file whose first line is sent to SLSKD_URL
    "IMPORT_REVIEW_QUARANTINE_DIR",      # directory library files are moved into
    "MUSIC_FORMAT_QUARANTINE_DIR",       # directory library files are moved into
})

# Pinned by every shipped Compose file's environment: block, plus the
# operator-only keys above (same layer: Compose environment only).
DEPLOYMENT_KEYS = frozenset({"PUID", "PGID", "TZ", "WEBCONTROL_PORT"}) | OPERATOR_KEYS

# Container-side absolute paths (must match the Compose mount targets).
CONTAINER_KEYS = frozenset({
    "MUSIC_ROOT",
    "DOWNLOADS_ROOT",
    "BEETS_CONFIG",
    "BEETS_LOG",
    "BEETSDIR",
    "WEB_MANAGER_DATA_DIR",
    "BEETS_TRANSACTION_DIR",
    # Deprecated container aliases (see DEPRECATED_CONTAINER_ALIASES).
    "MUSIC_LIBRARY_PATH",
    "BEETS_MUSIC_DIR",
    "DOWNLOAD_PATH",
    # Deprecated: direct Beets DB path. Web Manager must not open the Beets
    # library; removal is tracked with BI-12 (library-transaction owner).
    "BEETS_LIBRARY",
})

# Exposed in the past, never read by the application.
DEAD_KEYS = frozenset({"PLAYLIST_DIR", "BEETS_SQLITE_TIMEOUT", "WEB_MANAGER_PATH", "BEETS_VERSION_PROBE_TIMEOUT_SECONDS"})

# Deprecated container aliases -> canonical container variable.
DEPRECATED_CONTAINER_ALIASES: Dict[str, str] = {
    "MUSIC_LIBRARY_PATH": "MUSIC_ROOT",
    "BEETS_MUSIC_DIR": "MUSIC_ROOT",
    "DOWNLOAD_PATH": "DOWNLOADS_ROOT",
}

# Application settings and secrets the Settings page may save and the boot
# loader may load. Every key in routes_setup._SETTING_METADATA, .env.example
# and the built-in fallback template must be classified (enforced by tests).
APP_KEYS = frozenset({
    "DEMO_MODE",
    "BEETS_LONG_OPERATION_MAX_SECONDS",
    "BEETS_LONG_OPERATION_POLL_SECONDS",
    "BEETS_ARTIST_RECONCILE_TIMEOUT_SECONDS",
    "BEETS_WEB_USERNAME",
    "BEETS_WEB_AUTH_MIN_LENGTH",
    "BEETS_WEB_PASSWORD_MIN_LENGTH",
    "BEETS_OUTBOUND_TIMEOUT_SECONDS",
    "BEETS_OUTBOUND_TOTAL_TIMEOUT_SECONDS",
    "BEETS_OUTBOUND_MAX_REDIRECTS",
    "BEETS_OUTBOUND_MAX_RESPONSE_BYTES",
    "MB_TEXT_USABLE_SCORE",      # import matching clean-retry tuning knob
    "MB_EDITION_PREFERENCE",     # preferred edition format/country/type (secondary to fit)
    "WIKIMEDIA_CONTACT",         # optional contact in the Wikimedia User-Agent (read live)
    "ARTIST_PHOTO_SERVE_VERIFIED_ONLY",  # auto|true: old name-matched photos until the backfill (read live)
    "AI_BASE_URL",
    "AI_MODEL",
    "PLEX_URL",
    "PLEX_MUSIC_SECTION",
    "PLEX_FS_GID",                # read once at app_runtime import (restart)
    "PLEX_SYNC_AUTO_CHMOD",       # read once at app_runtime import (restart)
    "PLEX_SYNC_AUTO_TOUCH",       # read once at app_runtime import (restart)
    "PLEX_SYNC_AUTO_REFRESH",     # read once at app_runtime import (restart)
    "PLEX_SYNC_MAX_REPAIR_PATHS",  # read once at app_runtime import (restart)
    "LIDARR_URL",
    "SLSKD_URL",
    "SLSKD_SLSK_USERNAME",
    "QBITTORRENT_URL",
    "QBITTORRENT_USERNAME",
    "QBITTORRENT_CATEGORY",
    "SPOTIFY_CLIENT_ID",
    "PLAYLIST_AUTO_SYNC",
    "PLAYLIST_AUTO_SYNC_INTERVAL",
    "PLAYLIST_DOWNLOAD_METHODS",
    "PLAYLIST_MIN_DOWNLOAD_SECONDS",
    "YTDLP_PO_PROVIDER_URL",
    "SPOTIFLAC_SERVICES",
    "SPOTIFLAC_AUTO_INSTALL",
    "RECOVER_OWNED_ACCOUNTS",  # read live via os.environ on each recover call
    "LIBRARY_SNAPSHOT_AUTO",  # read live on every use (backend/library_snapshot.py)
    "LIBRARY_SNAPSHOT_FULL_TIME",  # read live on every use (backend/library_snapshot.py)
    "LIBRARY_SNAPSHOT_DEFER_MAX_HOURS",  # read live on every use (backend/library_snapshot.py)
    "LIBRARY_SNAPSHOT_FOLDER_CHECK_MINUTES",  # read live on every use (backend/library_snapshot.py)
    "LIBRARY_SNAPSHOT_LIDARR_POLL_MINUTES",  # read live on every use (backend/library_snapshot.py)
    "JOB_STARTUP_LOAD_LIMIT",  # read once at job_engine import (restart)
    "JOB_RETENTION_DAYS",      # read once at job_engine import (restart)
})

SECRET_KEYS = frozenset({
    "BEETS_WEB_PASSWORD",
    "BEETS_WEB_AUTH_TOKEN",
    "BEETS_WEBMANAGER_API_KEY",
    "OPENAI_API_KEY",
    "OPENROUTER_API_KEY",
    "AI_API_KEY",
    "ACOUSTID_API_KEY",
    "ACOUSTID_USER_KEY",
    "ACOUSTID_KEY",
    "DISCOGS_TOKEN",
    "DISCOGS_USER_TOKEN",
    "LISTENBRAINZ_TOKEN",
    "SPOTIFY_CLIENT_SECRET",
    "PLEX_TOKEN",
    "LIDARR_API_KEY",
    "SLSKD_API_KEY",
    "SLSKD_SLSK_PASSWORD",
    "QBITTORRENT_PASSWORD",
})

# Legacy name -> canonical name, for legacy_env_value. Order matters when a
# canonical name has several: the first non-blank one wins.
LEGACY_ENV_ALIASES: Dict[str, str] = {
    "QBIT_URL": "QBITTORRENT_URL",
    "QB_URL": "QBITTORRENT_URL",
    "QBIT_USER": "QBITTORRENT_USERNAME",
    "QB_USER": "QBITTORRENT_USERNAME",
    "QBIT_PASS": "QBITTORRENT_PASSWORD",
    "QB_PASS": "QBITTORRENT_PASSWORD",
    "QBIT_CATEGORY": "QBITTORRENT_CATEGORY",
    "QBIT_FILTER": "QBITTORRENT_FILTER",
    "BEETS_WEB_TOKEN": "BEETS_WEB_AUTH_TOKEN",
    "DISCOGS_USER_TOKEN": "DISCOGS_TOKEN",
    "ACOUSTID_KEY": "ACOUSTID_API_KEY",
    "PLEX_SECTION_KEY": "PLEX_MUSIC_SECTION",
    "BEETS_MUSIC_ROOT": "PLEX_BEETS_MUSIC_ROOT",
    "YTDLP_COOKIES_BROWSER": "YTDLP_COOKIES_FROM_BROWSER",
}

# Read from the process environment only; docs/CONFIGURATION.md lists each one
# (tests/test_env_contract.py keeps code, this set and the docs in step).
ENV_ONLY_KEYS = frozenset({
    # Legacy aliases not already in another layer.
    "QBIT_URL", "QB_URL", "QBIT_USER", "QB_USER", "QBIT_PASS", "QB_PASS",
    "QBIT_CATEGORY", "QBIT_FILTER", "BEETS_WEB_TOKEN", "PLEX_SECTION_KEY",
    "BEETS_MUSIC_ROOT", "YTDLP_COOKIES_BROWSER",
    # Retired; only beets_embedded.LEGACY_SETTINGS reads it, to report it as ignored.
    "BEETS_WEBMANAGER_API_KEY_FILE",
    # Credentials and state files.
    "BEETS_WEB_AUTH_TOKEN_FILE", "BEETS_WEB_INITIAL_PASSWORD_FILE", "BEETS_WEB_PASSWORD_FILE",
    "BEETS_WEB_PERSISTED_PASSWORD_FILE", "BEETS_WEB_PERSISTED_USERNAME_FILE",
    "BEETS_WEB_SECRET_KEY", "BEETS_WEB_SECRET_KEY_FILE", "BEETS_WEB_SETUP_STATE_FILE",
    "LIDARR_API_KEY_FILE", "LIDARR_URL_FILE", "QBITTORRENT_PASSWORD_FILE", "QBITTORRENT_URL_FILE",
    "QBITTORRENT_USERNAME_FILE", "PLEX_CLIENT_IDENTIFIER_FILE", "AI_BATCH_STATE_DIR",
    "AI_PENDING_REVIEW_FILE", "BEETS_SCAN_STATE_FILE", "BEETS_SUBMISSION_DRAFTS",
    "IMPORT_REVIEW_AUTO_IMPORTS_FILE", "METADATA_CACHE_DIR", "MUSIC_FORMAT_PREFS_FILE",
    "MUSIC_FORMAT_REPLACEMENT_STATUS_FILE", "PLAYLIST_DOWNLOAD_ROOT", "PLAYLIST_JOB_STATE_DIR",
    "RECOVERY_ADVANCE_CACHE_DIR", "RECOVERY_CARRIER_STATE_DIR", "UNMATCHED_DRAFT_DIR",
    "YTDLP_RUNTIME_BIN_DIR",
    # Web server and engine.
    "BEETS_ALLOWED_ROOTS", "BEETS_CONFIG_CONTENT_MAX_CHARS", "BEETS_ENABLE_LEGACY_LOCAL_SCAN",
    "BEETS_WEBMANAGER_IMPORT_ROOTS", "BEETS_WEB_DURABLE_JOBS", "BEETS_WEB_MAX_CONTENT_LENGTH",
    "BEETS_WEB_MAX_FORM_MEMORY_SIZE", "BEETS_WEB_MAX_FORM_PARTS", "BEETS_WEB_SESSION_HOURS",
    "BEETS_WEB_URL", "PROVIDER_MAX_ATTEMPTS", "RECOVERY_ADVANCE_INTERVAL_SECONDS",
    "RECOVERY_ADVANCE_RECHECK_FLOOR_SECONDS", "WEBCONTROL_THREADS",
    "WEBMANAGER_MISSING_SCAN_BUDGET_S",
    # AI batches, imports, audio probes and metadata.
    "ACOUSTID_MIN_INTERVAL_SECONDS", "AI_BATCH_AI_TIMEOUT", "AI_BATCH_MAX_AI_WORKERS",
    "AI_BATCH_STALE_SECONDS", "AUDIO_DECODE_MD5_TIMEOUT", "AUDIO_FFMPEG_TIMEOUT",
    "AUDIO_FFPROBE_FAST_TIMEOUT", "AUDIO_FFPROBE_TIMEOUT", "IMPORT_TARGET_PREVIEW_CACHE_TTL",
    "IMPORT_SCAN_MAX_ENTRIES", "IMPORT_SCAN_MAX_SECONDS",
    "MB_RELEASE_TRACKLIST_DISK_CACHE_TTL", "MUSIC_FORMAT_REPLACEMENT_BACKOFF_SECONDS",
    "MUSIC_FORMAT_REPLACEMENT_MAX_ATTEMPTS", "RELEASE_ART_CACHE_MAX_MB",
    # Playlists and Plex.
    "PLAYLIST_CHANNEL_ARTIST_ALIASES", "PLAYLIST_DOWNLOAD_BATCH_SIZE", "PLAYLIST_DOWNLOAD_MAX_ROUNDS",
    "PLAYLIST_MB_REPAIR_ARTIST_SCORE", "PLAYLIST_MB_REPAIR_MIN_MB_SCORE", "PLAYLIST_MB_REPAIR_TITLE_SCORE",
    "PLAYLIST_PATH_ROOT_ALIASES", "PLAYLIST_SLSKD_BUSY_RETRIES", "PLAYLIST_SLSKD_TIMEOUT",
    "PLAYLIST_WARM_INDEX", "PLEX_API_TIMEOUT", "PLEX_BEETS_MUSIC_ROOT", "PLEX_INDEX_CACHE_TTL",
    "PLEX_INDEX_PAGE_SIZE", "PLEX_INDEX_TIMEOUT", "PLEX_MUSIC_ROOT", "PLEX_MUSIC_ROOTS",
    "PLEX_PLAYLIST_CHUNK_SIZE", "PLEX_SCAN_TIMEOUT", "PLEX_SYNC_MAX_FALLBACK_SEARCHES",
    "PLEX_SYNC_MAX_UNMATCHED_REPLACE", "PLEX_SYNC_MIN_MATCH_RATIO",
    # Acquisition.
    "ALLOW_TORRENT_SOURCE_MOVE", "LIDARR_MUSIC_ROOT", "LIDARR_WANTED_DEADLINE_SECONDS",
    "QBITTORRENT_FILTER", "QBIT_PATH_ALIASES", "QBIT_REPAIR_ALLOWED_ROOTS",
    "QBITTORRENT_IMPORT_CATEGORY", "QBITTORRENT_IMPORT_TAG",
    "SLSKD_FALLBACK_METHODS", "SPOTIFLAC_INPUT_SOURCES", "SPOTIFLAC_PIP_PACKAGE", "SPOTIFLAC_TIMEOUT",
    "TORRENT_SOURCE_ROOTS", "YTDLP_AUTH_SMOKE_TTL", "YTDLP_AUTH_SMOKE_URL", "YTDLP_BGUTIL_PIP_PACKAGE",
    "YTDLP_COOKIES_FROM_BROWSER", "YTDLP_COOKIES_FROM_BROWSER_FALLBACK", "YTDLP_PIP_FALLBACK_PACKAGE",
    "YTDLP_PIP_PACKAGE", "YTDLP_REQUIRE_YOUTUBE_AUTH", "YTDLP_YOUTUBE_CLIENTS",
    "YTDLP_YOUTUBE_IMPERSONATE", "YTDLP_YOUTUBE_TEST_URL",
})

# Read by the code but not product configuration, so not documented as such:
# the OS search path, a test-only setup bypass, and the setup path overrides
# routes_setup._BLOCKED_ENV_NAMES hides from the Settings API (test isolation).
INTERNAL_ENV_KEYS = frozenset({
    "PATH",
    "BEETS_SKIP_ENGINE_CHECK",
    "SETUP_COMPLETE_FILE",
    "SETUP_ENV_EXAMPLE_FILE",
    "SETUP_ENV_FILE",
    "SETUP_SETTINGS_FILE",
})

LOADABLE_LAYERS = frozenset({LAYER_APP, LAYER_SECRET})

# Keys whose value is read once at import time by a module constant, so a
# Settings change needs a restart even though the boot loader supports it.
_RESTART_APP_KEYS = frozenset({
    "BEETS_WEB_AUTH_DISABLED",
    "BEETS_TRUSTED_PROXIES",
    "BEETS_WEB_SESSION_COOKIE_SECURE",
    "BEETS_OUTBOUND_TIMEOUT_SECONDS",
    "BEETS_OUTBOUND_TOTAL_TIMEOUT_SECONDS",
    "BEETS_OUTBOUND_MAX_REDIRECTS",
    "BEETS_OUTBOUND_MAX_RESPONSE_BYTES",
    "BEETS_LONG_OPERATION_MAX_SECONDS",
    "BEETS_LONG_OPERATION_POLL_SECONDS",
    "SPOTIFLAC_SERVICES",
    "BEETS_ARTIST_RECONCILE_TIMEOUT_SECONDS",
    "DISCOGS_TOKEN",
    "SLSKD_API_KEY",
    "DEMO_MODE",
    # PLEX_URL/PLEX_TOKEN are absent on purpose: plex_service._plex_settings
    # reads os.environ on every call, so they apply live.
    "LIDARR_URL",
    "LIDARR_API_KEY",
    "SLSKD_URL",
    "QBITTORRENT_URL",
    "QBITTORRENT_USERNAME",
    "QBITTORRENT_PASSWORD",
    "QBITTORRENT_CATEGORY",
    "PLAYLIST_AUTO_SYNC",
    "PLAYLIST_AUTO_SYNC_INTERVAL",
    "PLAYLIST_DOWNLOAD_METHODS",
    "PLAYLIST_MIN_DOWNLOAD_SECONDS",
    "PLEX_FS_GID",
    "PLEX_SYNC_AUTO_CHMOD",
    "PLEX_SYNC_AUTO_TOUCH",
    "PLEX_SYNC_AUTO_REFRESH",
    "PLEX_SYNC_MAX_REPAIR_PATHS",
    "YTDLP_PO_PROVIDER_URL",
    "YTDLP_COOKIE_FILE",
    "YTDLP_ALLOW_BROWSER_COOKIES",
    "YTDLP_NETRC_FILE",
    "JOB_STARTUP_LOAD_LIMIT",
    "JOB_RETENTION_DAYS",
})


def classify(name: str) -> str:
    """Return the layer of an environment variable name."""
    key = (name or "").strip()
    if key in HOST_KEYS:
        return LAYER_HOST
    if key in DEAD_KEYS:
        return LAYER_DEAD
    if key in DEPLOYMENT_KEYS:
        return LAYER_DEPLOYMENT
    if key in CONTAINER_KEYS:
        return LAYER_CONTAINER
    if key in SECRET_KEYS:
        return LAYER_SECRET
    if key in APP_KEYS:
        return LAYER_APP
    if key in ENV_ONLY_KEYS:
        return LAYER_ENV_ONLY
    return LAYER_UNKNOWN


def reported_layer(name: str) -> str:
    """The layer the Settings API shows: env-only names stay ``unknown``, the
    value that API has always returned for them."""
    layer = classify(name)
    return LAYER_UNKNOWN if layer == LAYER_ENV_ONLY else layer


def is_secret_name(name: str) -> bool:
    """True for a secret variable, or a legacy alias of one."""
    return name in SECRET_KEYS or LEGACY_ENV_ALIASES.get(name) in SECRET_KEYS


def apply_mode(name: str) -> str:
    """How a change to ``name`` takes effect: live, restart or deploy."""
    layer = classify(name)
    if layer in (LAYER_HOST, LAYER_DEPLOYMENT, LAYER_CONTAINER):
        return APPLY_DEPLOY
    if name in _RESTART_APP_KEYS:
        return APPLY_RESTART
    return APPLY_LIVE


def is_loadable(name: str) -> bool:
    """True when a saved value for ``name`` may enter the process env."""
    return classify(name) in LOADABLE_LAYERS


def is_saveable(name: str) -> bool:
    """True when the Settings page may save ``name``."""
    return classify(name) in LOADABLE_LAYERS


# Names that had a non-blank value in the process environment before the
# saved settings file was loaded: values Docker/Compose set. Such a value
# wins over a saved one at every restart (load_saved_env_into_environ never
# overrides it), so saving one from the Settings page would apply until the
# next restart and then silently revert. None until the boot loader records it.
_BOOT_ENV_PINNED: Optional[frozenset] = None


def record_boot_environment(environ: Optional[Dict[str, str]] = None) -> None:
    """Snapshot the Docker-set names; called once, before the saved file loads."""
    global _BOOT_ENV_PINNED
    env = os.environ if environ is None else environ
    _BOOT_ENV_PINNED = frozenset(k for k, v in env.items() if str(v or "").strip())


def pinned_by_boot_environment(name: str) -> bool:
    """True when Docker/Compose set ``name`` (non-blank) at boot."""
    return _BOOT_ENV_PINNED is not None and name in _BOOT_ENV_PINNED


# ── Container paths ──────────────────────────────────────────────────────────

def _absolute_or_none(value: str) -> Optional[str]:
    text = (value or "").strip()
    if not text:
        return None
    # Container paths are POSIX; os.path.isabs also accepts a native absolute
    # path so the same code runs in local (non-container) test environments.
    if not (text.startswith("/") or os.path.isabs(text)):
        return None
    return text


_warned_aliases: set = set()


def _warn_once(message: str, *args) -> None:
    key = message % args if args else message
    if key in _warned_aliases:
        return
    _warned_aliases.add(key)
    log.warning(message, *args)


def legacy_env_value(canonical: str, *, environ: Optional[Dict[str, str]] = None) -> str:
    """Raw value of ``canonical``, else of its first non-blank legacy alias
    (LEGACY_ENV_ALIASES), else "". Using an alias logs its name once, never
    its value."""
    env = os.environ if environ is None else environ
    raw = env.get(canonical, "")
    if raw.strip():
        return raw
    for alias, target in LEGACY_ENV_ALIASES.items():
        if target == canonical and env.get(alias, "").strip():
            _warn_once("%s is deprecated; set %s instead.", alias, canonical)
            return env[alias]
    return raw


def warn_legacy_env_aliases(environ: Optional[Dict[str, str]] = None) -> None:
    """Boot check, so an alias is reported even if its reader runs late."""
    for canonical in dict.fromkeys(LEGACY_ENV_ALIASES.values()):
        legacy_env_value(canonical, environ=environ)


def container_path(canonical: str, default: str, *, environ: Optional[Dict[str, str]] = None) -> str:
    """Resolve a container-side absolute path from its canonical variable,
    then its deprecated aliases, then ``default``.

    Relative values (a host-side value such as ``./downloads`` that leaked
    into the container) are ignored with a warning, never used: a container
    path must be absolute.
    """
    env = os.environ if environ is None else environ
    raw = env.get(canonical, "")
    value = _absolute_or_none(raw)
    if value:
        return value
    if raw.strip():
        # Only the name: the raw value is operator input and is not logged.
        _warn_once("Ignoring %s: container paths must be absolute; using the default.", canonical)
    for alias, target in DEPRECATED_CONTAINER_ALIASES.items():
        if target != canonical:
            continue
        alias_raw = env.get(alias, "")
        alias_value = _absolute_or_none(alias_raw)
        if alias_value:
            # Dockerfile ENV sets MUSIC_LIBRARY_PATH=/music and
            # DOWNLOAD_PATH=/downloads; only warn when an operator chose a
            # different value through the deprecated name.
            if alias_value != default:
                _warn_once("%s is deprecated; set %s instead.", alias, canonical)
            return alias_value
    return default


def music_root(environ: Optional[Dict[str, str]] = None) -> str:
    return container_path("MUSIC_ROOT", "/music", environ=environ)


def downloads_root(environ: Optional[Dict[str, str]] = None) -> str:
    return container_path("DOWNLOADS_ROOT", "/downloads", environ=environ)


UNSAFE_DOWNLOADS_ROOT_MESSAGE = (
    "DOWNLOADS_ROOT is the filesystem root or overlaps the music library (MUSIC_ROOT), so it is "
    "not used for any download, import or cleanup operation. Set DOWNLOADS_ROOT to a separate "
    "downloads mount that is neither inside nor around the library."
)


def unsafe_root_reason(root, music_root_path) -> str:
    """Why a configured download/staging root must not authorize file
    operations, or "" when it may: the filesystem root, or a root that
    overlaps the music library (equal to it, inside it, or containing it)."""
    try:
        rp = Path(os.path.realpath(str(root)))
        mp = Path(os.path.realpath(str(music_root_path)))
    except (TypeError, ValueError):
        return "it is not a valid path"
    if rp == Path(rp.anchor):
        return "it is the filesystem root"
    if rp == mp or mp in rp.parents or rp in mp.parents:
        return "it overlaps the music library"
    return ""


def safe_roots(name: str, roots: Iterable, music_root_path) -> Tuple[Path, ...]:
    """``roots`` without the unsafe ones (fail closed); each dropped root is
    logged as an error naming the setting."""
    kept: List[Path] = []
    for root in roots:
        reason = unsafe_root_reason(root, music_root_path)
        if reason:
            log.error("%s entry %s is ignored: %s.", name, root, reason)
        elif Path(root) not in kept:
            kept.append(Path(root))
    return tuple(kept)


def beets_config_file(environ: Optional[Dict[str, str]] = None) -> str:
    return container_path("BEETS_CONFIG", "/config/config.yaml", environ=environ)


def url_has_userinfo(url: str) -> bool:
    """True when ``url`` carries (or would be read as carrying) userinfo:
    any "@", also percent-encoded (%40) or a compatibility form such as the
    fullwidth U+FF20 that NFKC normalization turns into "@" (#208)."""
    return "@" in unicodedata.normalize("NFKC", urllib.parse.unquote(url or ""))


# Where the authority part of a URL in free text can end at the latest.
# Quotes do not end it: a password may hold ' or " (#892 G5); a quoted URL
# followed by an "@" before the next space only over-masks (fails closed).
_URL_AUTHORITY_END_RE = re.compile(r"[\s<>`]|://")
_URL_AUTHORITY_END_KEEP_SPACES_RE = re.compile(r"[\r\n<>`]|://")


def url_userinfo_spans(text: str, *, spaces_end_url: bool = True) -> List[Tuple[int, int]]:
    """(start, end) of every URL userinfo in ``text``: from just after
    ``scheme://`` to the LAST ``@`` before the next whitespace or
    ``://``. A raw ``/ ? # @ : ' "`` inside a password, or a user-only token
    (``https://TOKEN@host``), is therefore inside the span (#239 F-3,
    #351 N2). With ``spaces_end_url=False`` (one config line) a space does
    not end the URL either, so a password holding a space is covered too.
    Fails closed: an ``@`` later in a path (``http://h/a@b``) also yields a
    span, over-redacting rather than leaking. Linear in len(text)."""
    end_re = _URL_AUTHORITY_END_RE if spaces_end_url else _URL_AUTHORITY_END_KEEP_SPACES_RE
    spans: List[Tuple[int, int]] = []
    pos = 0
    while True:
        start = text.find("://", pos)
        if start < 0:
            return spans
        auth = start + 3
        m = end_re.search(text, auth)
        end = m.start() if m else len(text)
        at = text.rfind("@", auth, end)
        if at > auth:
            spans.append((auth, at))
        pos = max(end, auth)


def redact_url_userinfo_in_text(text: str, mask: str = "[REDACTED]") -> str:
    """``text`` with every URL userinfo (see url_userinfo_spans) replaced by ``mask``."""
    out: List[str] = []
    pos = 0
    for start, end in url_userinfo_spans(text):
        out.append(text[pos:start] + mask)
        pos = end
    out.append(text[pos:])
    return "".join(out)


def redact_url_userinfo(url: str) -> str:
    """``url`` without ``user:pass@``, query or fragment, for display/logs."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return "<invalid-url>"
    if url_has_userinfo(url) and ("@" not in parts.netloc or not parts.scheme or not parts.netloc):
        # Unencoded / ? # in a password, no scheme, or "http:/u:p@h": the
        # parser did not see the userinfo, so fail closed.
        return "<redacted-url>"
    netloc = parts.netloc.rpartition("@")[2]
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, "", ""))


# Beets config.yaml keys whose values are secrets. The single list shared by
# the config editor's redaction (config_service) and the setup preview diff
# masker (beets_plugins). Includes the secret keys Beets and its bundled
# plugins mark ``redact=True``; identifiers Beets also redacts (user,
# username, userid, client_id, prefix, google_engine) are left out because
# the editor refuses to save a redacted placeholder.
SECRET_CONFIG_KEYS = frozenset({
    "apikey", "api_key", "api_token", "apisecret", "auth_token", "token", "user_token",
    "pass", "password", "passphrase", "pwd", "secret", "client_secret",
    "access_token", "refresh_token", "fanarttv_key", "genius_api_key",
    "google_key", "lastfm_key",
})
_SECRET_KEY_WORDS = ("password", "passwd", "passphrase", "secret", "token", "bearer", "credential")
_SECRET_QUERY_KEYS = ("token", "key", "secret", "pass", "pwd", "session", "auth", "signature", "sig")


def is_secret_config_key(key: str) -> bool:
    """A config.yaml key whose value is treated as a secret: the exact list
    above, any ``*key``/``*pass``/``*pwd`` suffix (not ``*bypass``), ``auth*`` prefix, or a key
    containing a secret word (SEC-237-5). One predicate for the config editor
    and the setup preview diff."""
    k = str(key).strip().strip("\"'").strip().lower()
    if not k:
        return False
    return (
        k in SECRET_CONFIG_KEYS
        or (k.endswith(("key", "pass", "pwd")) and not k.endswith("bypass")) or k.startswith("auth")
        or any(word in k for word in _SECRET_KEY_WORDS)
    )


# ponytail: values shorter than this are not masked by substring (masking "a"
# everywhere would wreck the text); the line-based redaction still hides them
# on ordinary ``key: value`` lines.
_MIN_MASKED_SECRET_LEN = 4


_QUERY_FIELD_RE = re.compile(r"""(?<=[?&;])([^=\s&;#?/'"]+)=([^\s&;#'"]+)""")


def redact_url_query_secrets_in_text(text: str, mask: str) -> str:
    """``text`` with the value of every secret-named ``?name=value`` query
    field replaced by ``mask`` where it is written: comments, short values
    and encoded forms included (train-1)."""
    def sub(m):
        name = urllib.parse.unquote_plus(m.group(1)).lower()
        if any(word in name for word in _SECRET_QUERY_KEYS):
            return m.group(1) + "=" + mask
        return m.group(0)
    return _QUERY_FIELD_RE.sub(sub, text) if "=" in text else text


def _url_secrets(value: str) -> Tuple[List[str], List[str]]:
    """Password from URL userinfo and values of secret-named query parameters.

    The whole userinfo (``https://TOKEN@host``, ``user:pass@``) is masked by
    position instead (mask_config_secret_values), so a user name that is
    also an ordinary word is not masked everywhere else (#896 QA F1)."""
    found: List[str] = []
    decoded: List[str] = []
    if "://" not in value:
        return found, decoded
    for start, end in url_userinfo_spans(value):
        # Not urlsplit's password: it stops at a raw "/" (#239 F-3).
        _user, sep, password = value[start:end].partition(":")
        if sep and password:
            found.append(password)
    try:
        parts = urllib.parse.urlsplit(value.strip())
        for field in re.split(r"[&;]", parts.query):
            name, _sep, raw = field.partition("=")
            if raw and any(word in urllib.parse.unquote_plus(name).lower() for word in _SECRET_QUERY_KEYS):
                # The value as written ("very%73ecret") is the form the text
                # holds (train-1); the decoded form is masked only where a
                # copy of it also appears.
                found.append(raw)
                decoded.append(urllib.parse.unquote_plus(raw))
    except ValueError:
        pass
    return found, decoded


_YAML_NULL_TAG = "tag:yaml.org,2002:null"
_YAML_BOOL_TAG = "tag:yaml.org,2002:bool"


class _ConfigSecrets:
    """What a config text holds that must not be shown: ``values`` are masked
    wherever they appear (as before); ``key_spans`` are (start, end) offsets
    of mapping keys inside a secret value, masked only where they are
    written; ``scalars`` lists every key and scalar (for the leak check)."""

    def __init__(self):
        self.values: set = set()
        self.key_spans: List[Tuple[int, int]] = []
        self.scalars: List[str] = []
        self.decoded: set = set()  # decoded URL query secrets: extra copies, never "unlocated"


def _compose_config(text: str):
    """The YAML node graph of every document in ``text`` (JSON included), or
    None when it is not YAML at all. Composing, unlike constructing, accepts
    unknown tags (``!foo``) and complex keys (``{[a, b]: c}``), never expands
    merge keys, and keeps aliases as shared nodes, so it is linear in the
    text and every node knows where it is written (Sec F3/F5)."""
    import yaml  # local: keep this module import-light
    try:
        return list(yaml.compose_all(text, Loader=yaml.SafeLoader))
    except Exception:  # yaml.YAMLError, RecursionError on absurd nesting, ...
        return None


def _walk_config(node, in_secret: bool, out: _ConfigSecrets, seen: set) -> None:
    # Nodes are visited at most twice, once per in_secret value: aliases share
    # nodes, so a "billion laughs" document is walked in linear time, and a
    # node anchored under a non-secret key but aliased under a secret one is
    # still collected as secret.
    import yaml
    if node is None:
        return
    mark = (id(node), in_secret)
    if mark in seen:
        return
    seen.add(mark)
    if isinstance(node, yaml.MappingNode):
        for k, v in node.value:
            child_secret = in_secret
            if isinstance(k, yaml.ScalarNode):
                out.scalars.append(k.value)
                if in_secret and k.value:
                    # A key inside a secret value is part of it (#892 F3b),
                    # whatever its type (#896 F3): masked where it is written.
                    out.key_spans.append((k.start_mark.index, k.end_mark.index))
                child_secret = in_secret or is_secret_config_key(k.value)
            else:
                _walk_config(k, in_secret, out, seen)
            _walk_config(v, child_secret, out, seen)
    elif isinstance(node, yaml.SequenceNode):
        for v in node.value:
            _walk_config(v, in_secret, out, seen)
    elif isinstance(node, yaml.ScalarNode):
        text = node.value
        if not text or node.tag in (_YAML_NULL_TAG, _YAML_BOOL_TAG):
            return
        out.scalars.append(text)
        if in_secret:
            out.values.add(text)
        raw, decoded = _url_secrets(text)
        out.values.update(s for s in raw if s)
        out.decoded.update(d for d in decoded if d and d not in raw)


def _config_secrets(text: str) -> Optional[_ConfigSecrets]:
    docs = _compose_config(text)
    if docs is None:
        return None
    out = _ConfigSecrets()
    seen: set = set()
    for doc in docs:
        _walk_config(doc, False, out, seen)
    return out


def config_secret_values(text: str) -> Optional[set]:
    """Every secret scalar in config text, found by parsing it as YAML (JSON
    included): values under secret keys at any depth (flow mappings, explicit
    ``? key`` entries, anchors read through aliases) plus URL userinfo
    passwords and secret query parameters. None if the text does not parse."""
    found = _config_secrets(text)
    return None if found is None else found.values


def config_scalars(text: str) -> Optional[List[str]]:
    """Every key and scalar value in config text as strings; None if it does not parse."""
    found = _config_secrets(text)
    return None if found is None else found.scalars


def _alternation(words) -> str:
    """One regex matching any of ``words``, built as a trie so matching
    costs the length of the text, not text x number of words (Sec F5)."""
    trie: Dict[str, Any] = {}
    for word in words:
        node = trie
        for ch in word:
            node = node.setdefault(ch, {})
        node[""] = True

    def emit(node) -> str:
        prefix = ""
        while len(node) == 1 and "" not in node:  # one child: no group needed
            (ch, node), = node.items()
            prefix += re.escape(ch)
        alts = [re.escape(ch) + emit(child) for ch, child in node.items() if ch]
        if not alts:
            return prefix
        body = alts[0] if len(alts) == 1 else "(?:" + "|".join(alts) + ")"
        return prefix + ("(?:" + body + ")?" if "" in node else body)

    return emit(trie)


def _secret_spans(text: str, values, opaque: str = "") -> List[Tuple[int, int]]:
    """Merged (start, end) spans of every occurrence of every value in
    ``text``, overlapping ones included, never inside an ``opaque``
    substring (an existing placeholder): an occurrence that overlaps one is
    masked only where the placeholder does not cover it. Single pass
    with the trie regex; falls back to str.find per value if the pattern is
    too deep to compile."""
    values = [v for v in values if v]
    if not values:
        return []
    found: List[Tuple[int, int]] = []
    try:
        pattern = re.compile("(?=(" + _alternation(values) + "))")
        found = [(m.start(1), m.end(1)) for m in pattern.finditer(text)]
    except (RecursionError, re.error, OverflowError):
        for value in values:
            pos = text.find(value)
            while pos >= 0:
                found.append((pos, pos + len(value)))
                pos = text.find(value, pos + 1)
        found.sort()
    if opaque and opaque in text:
        blocked = bytearray(len(text))
        pos = text.find(opaque)
        while pos >= 0:
            blocked[pos:pos + len(opaque)] = b"\x01" * len(opaque)
            pos = text.find(opaque, pos + len(opaque))
        # Keep the parts of a touching occurrence that the placeholder does
        # not cover: "abc[REDACTED]xyz" still masks abc and xyz (#896 N7).
        kept: List[Tuple[int, int]] = []
        for s, e in found:
            if 1 not in blocked[s:e]:
                kept.append((s, e))
                continue
            run = None
            for i in range(s, e):
                if blocked[i]:
                    if run is not None:
                        kept.append((run, i))
                        run = None
                elif run is None:
                    run = i
            if run is not None:
                kept.append((run, e))
        found = sorted(kept)
    merged: List[Tuple[int, int]] = []
    for start, end in found:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _replace_spans(text: str, spans, mask: str) -> str:
    out: List[str] = []
    pos = 0
    for start, end in spans:
        out.append(text[pos:start] + mask)
        pos = end
    out.append(text[pos:])
    return "".join(out)


def _mask_key_lines(original: str, shown: str, key_spans, mask: str) -> str:
    """Mask each key span on its own line: every line of ``shown`` that is
    that line of ``original`` (optionally behind one diff marker) gets the
    masked line. A line the redaction already changed or left out needs
    nothing more."""
    by_line: Dict[int, List[Tuple[int, int]]] = {}
    for start, end in key_spans:
        while start < end:
            line_start = original.rfind("\n", 0, start) + 1
            line_end = original.find("\n", start)
            line_end = len(original) if line_end < 0 else line_end
            by_line.setdefault(line_start, []).append((start, min(end, line_end)))
            start = line_end + 1
    masked: Dict[str, str] = {}
    for line_start, spans in by_line.items():
        line_end = original.find("\n", line_start)
        line = original[line_start:len(original) if line_end < 0 else line_end].rstrip("\r")
        rel = sorted((max(0, s - line_start), min(len(line), e - line_start)) for s, e in spans)
        merged: List[Tuple[int, int]] = []
        for s, e in rel:
            if merged and s <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
            elif s < e:
                merged.append((s, e))
        if merged:
            masked[line] = _replace_spans(line, merged, mask)
    if not masked:
        return shown
    out: List[str] = []
    # Split on "\n" only, as ``original`` was above: splitlines() also breaks
    # at a lone CR, U+0085, U+2028 and U+2029, and a key on such a line was
    # never matched (#896 N1).
    for raw in shown.split("\n"):
        body = raw.rstrip("\r")
        ending = raw[len(body):]
        if body in masked:
            raw = masked[body] + ending
        elif body[:1] in ("+", "-", " ") and body[1:] in masked:
            raw = body[:1] + masked[body[1:]] + ending
        out.append(raw)
    return "\n".join(out)


_LINE_KEY_RE = re.compile(r"""([^\s{}\[\],:"'#]+)["']?[ \t]*:(?=[ \t]|$)""")


def _mask_secret_keys_by_line(shown: str, mask: str) -> str:
    """For text that is not YAML at all: mask the rest of every line after
    a secret-looking ``key:`` (flow mappings included), and the more-indented
    lines under such a key when it ends its line. Fails closed (Sec F3)."""
    out: List[str] = []
    block_indent = None
    for raw in shown.splitlines(keepends=True):
        body = raw.rstrip("\r\n")
        ending = raw[len(body):]
        stripped = body.lstrip(" \t")
        indent = len(body) - len(stripped)
        if block_indent is not None:
            if not stripped or indent > block_indent:
                out.append((mask if stripped else "") + ending)
                continue
            block_indent = None
        for m in _LINE_KEY_RE.finditer(body):
            if is_secret_config_key(m.group(1)):
                if body[m.end():].strip(" \t"):
                    body = body[:m.end()] + " " + mask
                else:
                    block_indent = indent
                break
        out.append(body + ending)
    return "".join(out)


def mask_config_secret_values(original: str, shown: str, mask: str) -> str:
    """Mask, in ``shown`` (the line-redacted form of ``original``), every
    secret of ``original`` that is still visible: secret values wherever
    they appear, mapping keys inside a secret value where they are written,
    and every URL userinfo by position (comments included).

    When ``original`` is not YAML at all, every value after a
    secret-looking key is masked by line instead (fails closed).

    Fails closed (ValueError, no detail) when a secret could not be located:
    it is still present in the parsed masked text (escapes, folding), or it
    is not written verbatim in ``original`` and the masked text no longer
    parses so that cannot be checked (#324 F2)."""
    found = _config_secrets(original)
    if found is None:
        return redact_url_query_secrets_in_text(
            redact_url_userinfo_in_text(_mask_secret_keys_by_line(shown, mask), mask), mask)
    shown = _mask_key_lines(original, shown, found.key_spans, mask)
    secrets = [v for v in found.values if len(v) >= _MIN_MASKED_SECRET_LEN]
    if secrets:
        # Never mask inside an existing placeholder: a secret that is a
        # substring of the mask ("EDAC") would turn an untouched secret line
        # into "[R[REDACTED]TED]", which the editor then refuses (#896 N3).
        shown = _replace_spans(shown, _secret_spans(shown, secrets, opaque=mask), mask)
    copies = [d for d in found.decoded if len(d) >= _MIN_MASKED_SECRET_LEN]
    if copies:
        shown = _replace_spans(shown, _secret_spans(shown, copies, opaque=mask), mask)
    shown = redact_url_userinfo_in_text(shown, mask)
    # A secret can survive the masking above only where it is not written
    # verbatim: an escape ("\x58", "\u0058"), a doubled quote ('') or a folded
    # line. Re-parse (the costly part) only when that is possible.
    unlocated = any(v not in original for v in secrets)
    if unlocated or (secrets and "\\" in original) or any(c in v for v in secrets for c in " \t\r\n'\""):
        remaining = config_scalars(shown)
        if remaining is not None:
            pattern_hit = _secret_spans("\n".join(r.replace(mask, "\n") for r in remaining), secrets)
            if pattern_hit:
                raise ValueError("config secrets could not be redacted")
        elif unlocated:
            raise ValueError("config secrets could not be redacted")
    # Last, after the check above: masking half of a folded or escaped
    # query value here would hide the rest of it from that check.
    return redact_url_query_secrets_in_text(shown, mask)


# ── Private (mode 0600) files ────────────────────────────────────────────────

def create_private_file(path: Path, data: str, *, unique: bool = False) -> Path:
    """Create a new file holding ``data`` at mode 0600 and return its path.

    The mode is set atomically by ``os.open(O_CREAT|O_EXCL, 0o600)``, so the
    file never exists at the umask mode (it may hold secrets). An existing
    path (or symlink) is never reused: with ``unique`` a ``-1``, ``-2``...
    suffix is tried, otherwise ``FileExistsError`` is raised.
    """
    for attempt in range(100 if unique else 1):
        candidate = path if attempt == 0 else path.with_name(f"{path.name}-{attempt}")
        try:
            fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        except FileExistsError:
            if unique:
                continue
            raise
        try:
            if hasattr(os, "fchmod"):  # via the fd: never follows a swapped path
                try:
                    os.fchmod(fd, 0o600)
                except OSError as ex:
                    log.warning("Could not set mode 0600 on %s (%s)", candidate.name, type(ex).__name__)
            with os.fdopen(fd, "wb") as fh:
                fh.write(data.encode("utf-8"))
        except BaseException:
            try:
                os.unlink(candidate)
            except OSError:
                pass
            raise
        return candidate
    raise FileExistsError(f"no free file name for {path.name}")


def replace_private_file(path: Path, data: str) -> None:
    """Atomically replace ``path`` with ``data`` via a fresh 0600 temp file.

    The temp name is unique (mkstemp: O_EXCL, mode 0600), never a fixed
    ``<name>.tmp``: two concurrent saves each rename their own file, where
    one used to unlink the other's temp and fail (#183)."""
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data.encode("utf-8"))
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def ensure_private_mode(path: Path) -> None:
    """chmod 0600; a failure (e.g. a filesystem without POSIX modes) is logged."""
    try:
        os.chmod(path, 0o600)
    except OSError as ex:
        log.warning("Could not set mode 0600 on %s (%s)", path.name, type(ex).__name__)


# ── Saved settings file (/web-manager-data/.env) ─────────────────────────────

_ENV_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
MIGRATION_REPORT_NAME = ".env.migration.json"


def _parse_line_key(raw_line: str) -> Optional[str]:
    stripped = raw_line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    candidate = stripped[7:].strip() if stripped.startswith("export ") else stripped
    if "=" not in candidate:
        return None
    key = candidate.split("=", 1)[0].strip()
    return key if _ENV_NAME_RE.match(key) else None


def keys_to_migrate(keys: Iterable[str]) -> List[str]:
    """Saved keys that must not live in the application settings file."""
    out: List[str] = []
    for key in keys:
        if classify(key) in (LAYER_HOST, LAYER_DEPLOYMENT, LAYER_CONTAINER, LAYER_DEAD) and key not in out:
            out.append(key)
    return out


def migration_report_path(env_file: Path) -> Path:
    return env_file.with_name(MIGRATION_REPORT_NAME)


def migrate_saved_env_file(env_file: Path) -> Dict[str, object]:
    """One-time, idempotent removal of non-application keys from the saved
    settings file.

    Earlier releases seeded the file from the whole ``.env.example`` template
    on the first Settings save, which copied host-side Compose values such
    as ``DOWNLOADS_PATH=./downloads`` and ``BEETS_CONFIG_PATH=./beets`` into
    it; the boot loader then exported them into the process environment.
    This rewrites the file without host, deployment, container and dead
    keys, after saving a ``.env.bak-migration-<timestamp>`` backup (mode
    0600, it may hold secrets). Only key names are logged or reported.
    Returns the report dict (``removed`` is empty when nothing changed).
    """
    report: Dict[str, object] = {"removed": [], "backup": "", "at": None}
    try:
        text = env_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return report
    except Exception as ex:
        log.warning("Saved settings migration skipped: cannot read %s (%s)", env_file, type(ex).__name__)
        return report

    lines = text.splitlines()
    removed: List[str] = []
    kept: List[str] = []
    for line in lines:
        key = _parse_line_key(line)
        if key is not None and key in keys_to_migrate([key]):
            if key not in removed:
                removed.append(key)
            continue
        kept.append(line)
    if not removed:
        return report

    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = env_file.with_name(f"{env_file.name}.bak-migration-{stamp}")
    try:
        backup = create_private_file(backup, text, unique=True)
        replace_private_file(env_file, "\n".join(kept).rstrip() + "\n" if kept else "")
    except Exception as ex:
        log.warning("Saved settings migration failed for %s (%s); leaving file unchanged", env_file, type(ex).__name__)
        return report

    report = {"removed": sorted(removed), "backup": backup.name, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    try:
        replace_private_file(migration_report_path(env_file), json.dumps(report, indent=2))
    except Exception as ex:
        log.warning("Could not write the settings migration report (%s)", type(ex).__name__)
    log.warning(
        "Removed %d deployment-only key(s) from saved settings %s: %s (backup: %s)",
        len(removed), env_file, ", ".join(sorted(removed)), backup.name,
    )
    return report


def read_migration_report(env_file: Path) -> Dict[str, object]:
    """Last migration report, for the System page/status (names only)."""
    try:
        data = json.loads(migration_report_path(env_file).read_text(encoding="utf-8"))
    except Exception:
        return {"removed": [], "removed_count": 0, "backup": "", "at": None}
    removed = [str(k) for k in (data.get("removed") or []) if isinstance(k, str)]
    return {
        "removed": removed,
        "removed_count": len(removed),
        "backup": Path(str(data.get("backup") or "")).name,
        "at": data.get("at"),
    }


def load_saved_env_into_environ(
    env_file: Path,
    *,
    environ: Optional[Dict[str, str]] = None,
    decode=None,
    blocked: Iterable[str] = (),
) -> Tuple[List[str], List[str]]:
    """Load application-layer keys from the saved settings file into the
    environment, never overriding a non-blank existing value.

    Returns ``(loaded, ignored)`` key-name lists. Non-application keys
    (host/deployment/container/dead/unknown) are ignored, never exported.
    """
    env = os.environ if environ is None else environ
    loaded: List[str] = []
    ignored: List[str] = []
    blocked_set = set(blocked)
    try:
        text = env_file.read_text(encoding="utf-8")
    except Exception:
        return loaded, ignored
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        candidate = stripped[7:].strip() if stripped.startswith("export ") else stripped
        if "=" not in candidate:
            continue
        key, raw_value = candidate.split("=", 1)
        key = key.strip()
        if key in blocked_set or not _ENV_NAME_RE.match(key):
            continue
        if not is_loadable(key):
            if key not in ignored:
                ignored.append(key)
            continue
        if env.get(key, "").strip():
            continue
        value = decode(raw_value) if decode else raw_value.strip()
        if "\n" in value or "\r" in value or len(value) > 4096:
            continue
        env[key] = value
        loaded.append(key)
    if ignored:
        log.warning("Ignored non-application key(s) in saved settings %s: %s", env_file, ", ".join(ignored))
    return loaded, ignored
