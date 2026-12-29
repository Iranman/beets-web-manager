"""First-run setup wizard API — registered on app after app.py initializes.

Read-only status/test endpoints plus a single settings-persistence endpoint.
Does not change how app.py itself loads config: env vars and config.yaml
remain authoritative. This module only adds:
  - GET  /api/setup/status         readiness snapshot for the wizard/health page
  - GET  /api/setup/env            masked .env editor metadata
  - POST /api/setup/env            update allowed .env keys and apply them to this process
  - POST /api/setup/test/ai        live AI provider connectivity test
  - POST /api/setup/test/musicbrainz
  - POST /api/setup/test/acoustid  fpcalc + AcoustID API test
  - POST /api/setup/test/plex
  - GET/POST /api/setup/settings   persisted settings not covered by env/config.yaml
  - GET  /health, /health/live, /health/ready   standard Docker/k8s-style probes
    (in addition to the existing /api/health — these use the unprefixed
    convention most container orchestrators expect by default)
"""
import backend.provider_boundary as provider_boundary
import copy
import importlib.util
import json
import os
import posixpath
import re
import secrets
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from flask import jsonify, request, session

# Imported after app.py has already defined app (circular-but-OK pattern,
# matches routes_jobs.py / routes_lidarr.py).
from app import app  # noqa: E402
from backend import config_layers  # noqa: E402
from backend.app_runtime import SECRET_NAME_PATTERN, SECRET_SCHEME_PATTERN, SECRET_VALUE_PATTERN  # noqa: E402
from backend.build_info import build_info  # noqa: E402
from backend.web_manager_config_store import (  # noqa: E402
    WebManagerConfigStore,
    WebManagerConfigStoreConflictError,
    WebManagerConfigStoreError,
)
# The auth-bootstrap helpers below are imported lazily, inside the functions
# that use them, rather than here at module scope: tests/test_routes_setup.py
# exercises this module against a minimal stub `app` module (just a bare
# Flask() instance, none of app.py's real helpers) to test the setup wizard
# in isolation without booting the full app -- a module-level import of
# app.py-only names would break that stub import for every test in the file.

# Default to /web-manager-data, not /config: neither docker-compose.yml nor
# docker-compose.full.yml mounts /config on the beets-web-manager service at
# all (that mount belongs to the beets engine service) -- combined with this
# service's read_only:true root filesystem, a /config default means every
# settings save (including the System page's browser-password change) fails
# closed with a 500 in the actual shipped configuration. /web-manager-data
# is the one mount this service is guaranteed to own and can write to
# (already used for .auth_token/.browser_password/.initial_admin_password).
_default_data_dir = os.environ.get("WEB_MANAGER_DATA_DIR", "/web-manager-data")
_SETTINGS_FILE = Path(os.environ.get("SETUP_SETTINGS_FILE", f"{_default_data_dir}/app_settings.json"))
_SETUP_COMPLETE_MARKER = Path(os.environ.get("SETUP_COMPLETE_FILE", f"{_default_data_dir}/.setup_complete"))
_SETUP_ENV_FILE = Path(os.environ.get("SETUP_ENV_FILE", f"{_default_data_dir}/.env"))
_ENV_EXAMPLE_FILE = Path(os.environ.get("SETUP_ENV_EXAMPLE_FILE", str(Path(__file__).parent / ".env.example")))
_ENV_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
# #977: the browser password is set or cleared only via /api/setup/account
# (current password + session revocation) or the stack .env, never /api/setup/env.
_ACCOUNT_MANAGED_ENV_NAMES = frozenset({"BEETS_WEB_PASSWORD", "BEETS_WEB_PASSWORD_FILE"})
ACCOUNT_MANAGED_PASSWORD_MESSAGE = (
    "The browser password cannot be changed here. Change it in Settings > Account, "
    "which asks for the current password and signs out other sessions."
)
AUTH_TOKEN_MANAGED_MESSAGE = (
    "The API token cannot be set or cleared here. Rotate it with Regenerate API token "
    "in Settings > Security, which asks for the current password, or set "
    "BEETS_WEB_AUTH_TOKEN in the stack .env and recreate the container."
)
_BLOCKED_ENV_NAMES = {"SETUP_ENV_FILE", "SETUP_ENV_EXAMPLE_FILE", "SETUP_SETTINGS_FILE", "SETUP_COMPLETE_FILE"}
_SECRET_ENV_PARTS = ("KEY", "TOKEN", "PASSWORD", "SECRET")
_PASSWORD_MIN_LENGTH_FLOOR = 12
_PASSWORD_MIN_LENGTH_DEFAULT = 16
_FALLBACK_AUTH_TOKEN_FILE = Path(os.environ.get("BEETS_WEB_AUTH_TOKEN_FILE", f"{_default_data_dir}/.auth_token"))
_PERSISTED_BROWSER_PASSWORD_FILE = Path(os.environ.get("BEETS_WEB_PERSISTED_PASSWORD_FILE", f"{_default_data_dir}/.browser_password"))
_INITIAL_BROWSER_PASSWORD_FILE = Path(os.environ.get("BEETS_WEB_INITIAL_PASSWORD_FILE", f"{_default_data_dir}/.initial_admin_password"))
_PERSISTED_BROWSER_USERNAME_FILE = Path(os.environ.get("BEETS_WEB_PERSISTED_USERNAME_FILE", f"{_default_data_dir}/.browser_username"))
_GENERATED_AUTH_TOKEN_FILE = _FALLBACK_AUTH_TOKEN_FILE
_FALLBACK_PLACEHOLDER_AUTH_SECRETS = {
    "admin", "password", "password1", "changeme", "changeit", "secret", "token",
    "default", "example", "letmein", "beets", "beetsweb", "setinenv", "setastrongownertoken",
}


def _fallback_auth_secret_usable(value: str) -> bool:
    """Standalone duplicate of app.py's _auth_secret_is_usable (length +
    placeholder check only, skipping the ${...}/? shell-substitution guard).
    Used only if app.py's real helper can't be imported -- e.g. routes_setup
    loaded against a minimal stub `app` module in tests/test_routes_setup.py
    -- so /api/setup/status degrades gracefully instead of 500ing."""
    secret = (value or "").strip()
    if len(secret) < 32:
        return False
    compact = re.sub(r"[^a-z0-9]+", "", secret.lower())
    return compact not in _FALLBACK_PLACEHOLDER_AUTH_SECRETS


def _password_min_length() -> int:
    """Browser passwords use a passphrase-friendly floor, separate from the
    machine API bearer-token floor enforced by app.py's _auth_secret_is_usable().
    """
    try:
        configured = int(os.environ.get("BEETS_WEB_PASSWORD_MIN_LENGTH", str(_PASSWORD_MIN_LENGTH_DEFAULT)))
    except ValueError:
        configured = _PASSWORD_MIN_LENGTH_DEFAULT
    configured = max(_PASSWORD_MIN_LENGTH_FLOOR, min(256, configured))
    return configured


def _password_looks_placeholder(value: str) -> bool:
    secret = (value or "").strip()
    compact = re.sub(r"[^a-z0-9]+", "", secret.lower())
    if "${" in secret or "?" in secret:
        return True
    if compact in _FALLBACK_PLACEHOLDER_AUTH_SECRETS:
        return True
    if compact.count("password") >= 2:
        return True
    return any(marker in compact for marker in ("changeme", "placeholder", "example", "setinenv"))


def _password_requirements_unmet(password: str) -> List[str]:
    """Returns unmet BEETS_WEB_PASSWORD requirements (empty list = passes)."""
    unmet: List[str] = []
    min_length = _password_min_length()
    if len(password) < min_length:
        unmet.append(f"at least {min_length} characters")
    if _password_looks_placeholder(password):
        unmet.append("not a placeholder password")
    return unmet
# Display-only catalog seed used when the image's .env.example is missing.
# It is never written to the saved settings file and lists application-layer
# keys only (backend/config_layers.py); Compose/host/container values live in
# docker-compose.yml.
_FALLBACK_ENV_TEMPLATE = """# Required owner/admin authentication
BEETS_WEB_AUTH_TOKEN=
BEETS_WEB_PASSWORD=
BEETS_WEB_USERNAME=admin
BEETS_WEB_AUTH_DISABLED=0
BEETS_WEB_AUTH_MIN_LENGTH=32
BEETS_WEB_PASSWORD_MIN_LENGTH=16
BEETS_TRUSTED_PROXIES=
BEETS_OUTBOUND_ALLOWLIST=

# AI provider keys
OPENAI_API_KEY=
OPENROUTER_API_KEY=
AI_API_KEY=
AI_BASE_URL=
AI_MODEL=

# Plex and Arr services
PLEX_URL=
PLEX_TOKEN=
LIDARR_URL=
LIDARR_API_KEY=

# Music metadata providers
ACOUSTID_API_KEY=
ACOUSTID_USER_KEY=
ACOUSTID_KEY=
DISCOGS_TOKEN=
DISCOGS_USER_TOKEN=
LISTENBRAINZ_TOKEN=
WIKIMEDIA_CONTACT=
ARTIST_PHOTO_SERVE_VERIFIED_ONLY=

# SLSKD and Soulseek
SLSKD_SLSK_USERNAME=
SLSKD_SLSK_PASSWORD=
SLSKD_API_KEY=
SLSKD_API_KEY_FILE=/config/slskd_api_key

# Spotify playlist parsing
SPOTIFY_CLIENT_ID=
SPOTIFY_CLIENT_SECRET=

# yt-dlp and direct-source helpers
YTDLP_COOKIE_FILE=/config/yt-dlp/cookies.txt
YTDLP_ALLOW_BROWSER_COOKIES=0
YTDLP_NETRC_FILE=/config/.netrc
YTDLP_PO_PROVIDER_URL=http://bgutil-provider:4416
YTDLP_JS_RUNTIMES=deno,node,quickjs
SPOTIFLAC_AUTO_INSTALL=0
SPOTIFLAC_CMD=

# Demo mode
DEMO_MODE=0
"""


def _app_version() -> str:
    return build_info()["version"]


# One source for the running build (backend/build_info.py): the image's
# baked BUILD_INFO.json (= its OCI labels), else the VERSION file.
_APP_VERSION = _app_version()
_APP_REVISION = build_info()["revision"]


def _config_store_for_target(target_file: Path) -> Tuple[WebManagerConfigStore, str]:
    """Resolve the durable, authoritative WebManagerConfigStore for a Web
    Manager state file. Web Manager durable state lives beneath
    WEB_MANAGER_DATA_DIR only -- a target that does not resolve under it is
    rejected rather than promoting its own parent directory to a writable
    config root (that would let any caller-supplied path widen the trust
    boundary). Tests may inject WEB_MANAGER_DATA_DIR to a temporary path;
    every Web Manager state file constant defaults beneath it, so this holds
    for both production defaults and test injection."""
    target = target_file.expanduser().resolve(strict=False)
    data_root = Path(os.environ.get("WEB_MANAGER_DATA_DIR", "/web-manager-data")).expanduser().resolve(strict=False)
    try:
        rel = target.relative_to(data_root)
    except ValueError as exc:
        raise WebManagerConfigStoreError(
            f"{target} is not beneath the Web Manager data root {data_root}"
        ) from exc
    return WebManagerConfigStore(data_root), rel.as_posix()


def _settings_store_for_target() -> Tuple[WebManagerConfigStore, str]:
    return _config_store_for_target(_SETTINGS_FILE)


def _remove_config_file(target_file: Path) -> bool:
    store, relative_name = _config_store_for_target(target_file)
    record = store.read_text_record(relative_name)
    if not record.get("exists"):
        return False
    store.remove(relative_name, expected_revision=record.get("revision"))
    return True


def _load_settings_record() -> Dict[str, Any]:
    try:
        store, relative_name = _settings_store_for_target()
        record = store.read_text_record(relative_name)
        if not record.get("exists"):
            return {"settings": {}, "revision": None}
        return {
            "settings": json.loads(record.get("content") or "{}"),
            "revision": record.get("revision"),
        }
    except Exception:
        return {"settings": {}, "revision": None}


def _load_settings() -> Dict[str, Any]:
    return dict(_load_settings_record().get("settings") or {})


def _setup_csrf_failure():
    """Require same-origin intent for first-run POST probes that make outbound checks."""
    if getattr(sys.modules.get("app"), "__routes_setup_test_stub__", False):
        return None
    try:
        from app import _csrf_request_allowed, _json_security_error, _security_auth_disabled
    except ImportError:
        return None
    if _security_auth_disabled():
        return None
    if not _csrf_request_allowed():
        return _json_security_error(403, "CSRF check failed")
    return None

_SECRET_MASK = "********"


def _mask(value: str) -> str:
    """A fixed placeholder for any configured secret (FE-16). It reveals
    neither characters nor length; the plaintext is only available through
    the re-authenticated reveal endpoint."""
    # Any present value is masked, falsy ones (0, False) too (#570): an
    # empty mask would let a posted-back echo erase the stored secret.
    return "" if value is None or value == "" else _SECRET_MASK


def _is_secret_env(name: str) -> bool:
    upper = name.upper()
    return config_layers.is_secret_name(upper) or any(part in upper for part in _SECRET_ENV_PARTS)


def _is_secret_setting_key(name: str) -> bool:
    """settings.json keys use the env secret rule plus the config.yaml one
    (which also catches ``passwd``, ``*pwd``, ``auth*``, ``credential``)."""
    return _is_secret_env(name) or config_layers.is_secret_config_key(name)


# A "key=" in a query or fragment (#access_token=...) or anywhere in free
# text and keyword DSNs ("host=x password=y", #599). Scanned run by run (a
# run of non-separator characters is a key when "=" follows it), so the scan
# is linear and a non-secret value is rescanned: a nested "?access_token="
# is matched on its own (#593).
# Spaces around "=" are allowed, as in a libpq DSN ("password = 'x'").
_SETTING_PARAM_KEY_RE = re.compile(r"([^=&#;?\s]+)(?:(\s*=\s*))?")
# A secret value ends only where "&", "#" or whitespace is followed by the
# next "key=" (#601 F2): any other separator (NBSP too) may be part of the
# secret, so it stays masked. A ";" never ends it, as on main: a secret may
# hold ";X=" and nothing tells that tail from an ODBC ";User Id=", so the
# rest of an ODBC string is masked too. One bounded key per separator: linear.
_SETTING_NEXT_KEY_RE = re.compile(r"[&#\s][^\s=&#;?'\"{]+\s*=")
# A quoted or braced part (ODBC "PWD={a b}") runs to its close, or to the
# end when unclosed (fail closed).
_SETTING_VALUE_CLOSE = {"'": "'", '"': '"', "{": "}"}

# Stand in for each cut until the fail-closed check has run, so a literal
# "********" in the stored value is never mistaken for a cut (#599 N2).
# _CUT is dropped with its "@"; _CUT_USER (a user-only token) keeps the "@"
# so "https://u:pass word@h/x" still trips the check.
_CUT, _CUT_USER = "\x00", "\x01"
# After the cuts: a user-only "TOKEN@host/path" or "TOKEN@host:port" written
# with %40 or U+FF20. A ":" or "/" after the host marks a URL authority, not an
# email domain (#595 item 2a); a bare "word@host" is left to the email exemption.
# The authority stops at any "?"/"#" ([^\s@?#]*): a ":" or "/" that appears only
# in a query/fragment is email content, not a port/path, and must not over-mask
# a "word@host?subject=a:b" contact email (#595 item 3 NB2).
_SETTING_USER_TOKEN_RE = re.compile(r"[^\s@]@[^\s@?#]*[:/]")
# Not userinfo: a digest-pinned image ("img@sha256:...") and "mailto:" (#595).
# The hash length is pinned to the algorithm (sha256=64, sha384=96, sha512=128
# hex) so a short-hex authority such as "token@sha256:8080" is not mistaken for
# a digest and left unmasked (#595 item 2a follow-up). The trailing non-hex
# guard also pins the *upper* bound: an over-long hex run ("sha256:<64hex>8080")
# is a credential, not a digest, so it is not stripped as one (#595 item 3 NB1).
_SETTING_DIGEST_RE = re.compile(
    r"@?sha(?:256:[0-9a-fA-F]{64}|384:[0-9a-fA-F]{96}|512:[0-9a-fA-F]{128})(?![0-9a-fA-F])")
_SETTING_MAILTO_RE = re.compile(r"(?i)\bmailto:")
# A registry with a port in a digest-pinned image name: "localhost:5000/img"
# or a dotted host. The host part holds one "." boundary only, so it is linear.
_SETTING_REGISTRY_RE = re.compile(r"(?:localhost|[^:/.@]+\.[^:/@]+):\d+/[^:@]+")

# Parameter names are matched by whole words (#601 F3, #595): "api_key",
# "X-API-Token", "pwd", and run-together words ending in a secret word
# ("apikey", "authToken"), with a plural or number ("tokens", "key2").
# "monkey", "author", "design", "keyword" are not.
_SECRET_PARAM_WORDS = frozenset(config_layers._SECRET_QUERY_KEYS + config_layers._SECRET_KEY_WORDS + (
    "authorization", "credentials", "sessionid"))
_SECRET_PARAM_SUFFIXES = ("key", "token", "secret", "pass", "pwd", "password", "passwd", "auth", "sig")
_NOT_SECRET_PARAM_WORDS = frozenset((
    "monkey", "donkey", "turkey", "hockey", "jockey", "whiskey", "sortkey",
    "compass", "surpass", "overpass", "underpass", "trespass"))
# A name that ends in one of these words names a count or a flag, not a
# secret ("session_count", "auth_bypass"); so does "sort_key" (#601 F3, #595).
# The exemption holds only when no word before the qualifier is a secret
# other than the weak "session"/"auth" (#642): "token_count",
# "password_bypass", "secret_sort_key", run-together "tokencount" stay
# masked. Anywhere else a qualifier exempts nothing (a "bypass" or "sort"
# prefix, a "*_bypass_key"), and a bare "bypass" is still a secret.
_NOT_SECRET_PARAM_LAST_WORDS = ("bypass", "count")
_WEAK_SECRET_PARAM_WORDS = frozenset(("session", "auth"))


def _secret_param_forms(words: Iterable[str]) -> set:
    forms = set()
    for w in words:
        w = w.rstrip("0123456789")
        forms.update((w, w[:-1]) if w.endswith("s") else (w,))
    return forms


def _is_secret_param_form(w: str) -> bool:
    return w in _SECRET_PARAM_WORDS or (w.endswith(_SECRET_PARAM_SUFFIXES) and w not in _NOT_SECRET_PARAM_WORDS)


def _is_secret_param_key(name: str) -> bool:
    words = [w for w in re.split(r"[^a-z0-9]+", urllib.parse.unquote_plus(name).lower()) if w]
    if len(words) > 1 and words[-1] in _NOT_SECRET_PARAM_LAST_WORDS:
        qualified = words[:-1]
    elif len(words) > 1 and words[-2:] == ["sort", "key"]:
        qualified = words[:-2]
    else:
        qualified = None
    if qualified is not None:
        return any(_is_secret_param_form(w) and w not in _WEAK_SECRET_PARAM_WORDS
                   for w in _secret_param_forms(qualified))
    forms = _secret_param_forms(words)
    # A run-together qualifier ("tokencount") is judged by its stem.
    stems = {w[:-len(q)] for w in forms for q in _NOT_SECRET_PARAM_LAST_WORDS if w.endswith(q) and len(w) > len(q)}
    return (any(_is_secret_param_form(w) for w in forms)
            or any(_is_secret_param_form(w) and w not in _WEAK_SECRET_PARAM_WORDS for w in stems))


def _secret_value_end(text: str, pos: int) -> int:
    i, n = pos, len(text)
    while i < n:
        c = text[i]
        close = _SETTING_VALUE_CLOSE.get(c)
        if close:
            i += 1
            while i < n and text[i] != close:
                i += 2 if text[i] == "\\" and close != "}" else 1
            i += 1
        elif (c in "&#" or c.isspace()) and _SETTING_NEXT_KEY_RE.match(text, i):
            break
        else:
            i += 1
    return min(i, n)


def _secret_param_spans(text: str) -> Iterable[Tuple[int, int]]:
    pos = 0
    while (m := _SETTING_PARAM_KEY_RE.search(text, pos)):
        pos = m.end()
        if m.group(2) is not None and _is_secret_param_key(m.group(1)):
            end = _secret_value_end(text, pos)
            if end > pos:
                yield pos, end
                pos = end


def _redact_secret_params(text: str) -> str:
    out, done = [], 0
    for start, end in _secret_param_spans(text):
        out.append(text[done:start] + _CUT)
        done = end
    return "".join(out) + text[done:]


_URL_SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*")


def _decode_setting_text(text: str) -> str:
    """``text`` %-decoded (double encoding too) and NFKC-normalized (#657)."""
    # Three decode rounds; a value still encoded after them is masked whole
    # by _cut_setting_text (#657).
    for _ in range(3):
        decoded = urllib.parse.unquote(text)
        if decoded == text:
            break
        text = decoded
    return unicodedata.normalize("NFKC", text)


def _redact_schemeless_userinfo(token: str) -> str:
    # "user:pass@host" with no "://" (#585). Only the part before any "://"
    # can be this token's userinfo; a token that starts with "scheme://" is
    # left to the span scan (#593 QA F1). A user-only "TOKEN@host/path" is
    # masked too (#599): an email address has no path after its domain.
    head = token.split("://", 1)[0]
    if head != token and _URL_SCHEME_RE.fullmatch(head):
        return token
    userinfo, at, host = head.rpartition("@")
    # A ":" written as "%3A", "%253A" or a full-width colon is still a ":"
    # (#642, #657).
    decoded = _decode_setting_text(userinfo)
    colon = ":" in decoded
    # A digest-pinned image is not userinfo, but a ":" other than a dotted
    # or localhost registry's port ("reg.x:5000/img") still is (#642):
    # "u:pw@sha256:..." and "u:5000/pw@sha256:..." are cut, and so is
    # "reg.x:5000/u%3Apw@sha256:..." (#657). A plain "reg.x:5000/pw@sha256:..."
    # is a registry image by its form and is shown.
    if _SETTING_DIGEST_RE.fullmatch(host) and (not colon or _SETTING_REGISTRY_RE.fullmatch(decoded)):
        return token
    lead = userinfo[:7] if userinfo[:7].lower() == "mailto:" else ""
    user = userinfo[len(lead):]
    colon = colon and ":" in _decode_setting_text(user)
    # A ":" or "/" after the host marks a URL authority (a port or a path), so
    # a user-only "TOKEN@host:port" / "TOKEN@host/path" is a credential, not an
    # email -- an email domain holds neither (#595 item 2a). A real digest is
    # exempted above, so "token@sha256:<64hex>" never reaches here. A bare
    # "word@host" stays shown (email exemption). Scan only the authority, up to
    # any "?"/"#": a ":" or "/" that appears solely in a query/fragment (a
    # "word@host?subject=a:b" contact email) is not a port/path marker and must
    # not over-mask the email (#595 item 3 NB2).
    authority_part = host.split("?", 1)[0].split("#", 1)[0]
    authority = ":" in authority_part or "/" in authority_part
    if user and (colon or authority):
        return lead + (_CUT if colon else _CUT_USER) + at + host + token[len(head):]
    return token


def _cut_setting_text(value: str) -> Optional[str]:
    """``value`` with each secret part replaced by a cut sentinel, or None
    when the whole value must be masked."""
    if _CUT in value or _CUT_USER in value:
        return None
    redacted = config_layers.redact_url_userinfo_in_text(value, _CUT)
    spaced = False

    def schemeless(m: "re.Match[str]") -> str:
        nonlocal spaced
        out = _redact_schemeless_userinfo(m.group(0))
        # A password may hold spaces, so text before a cut scheme-less
        # token may be the start of it (#601 F1): mask the whole value.
        spaced = spaced or (out != m.group(0) and bool(m.string[:m.start()].strip()))
        return out

    redacted = re.sub(r"\S+", schemeless, redacted)
    if spaced:
        return None
    # Secret-named parameters (?api_key=..., #585), by whole-word names.
    redacted = _redact_secret_params(redacted)
    # Fail closed (#593): an "@" left after the cuts, once %-decoded and
    # NFKC-normalized (%40, U+FF20), with a ":" before it may still be
    # userinfo the cuts missed; mask the whole value. A plain email stays.
    # Only the real cuts are dropped first (#599 N2). An encoded user-only
    # token with a path also masks the whole value.
    # Only a literal "@" pins a digest: digests are dropped before decoding,
    # so "u:S%40sha256:..." and "u:S＠sha256:..." leave an "@" (#657).
    check = _SETTING_DIGEST_RE.sub("", redacted.replace(_CUT + "@", "").replace(_CUT, "").replace(_CUT_USER, ""))
    check = _SETTING_MAILTO_RE.sub("", _decode_setting_text(check))
    if urllib.parse.unquote(check) != check:
        return None  # encoded deeper than _decode_setting_text decodes: fail closed
    at = check.rfind("@")
    if (at > 0 and ":" in check[:at]) or _SETTING_USER_TOKEN_RE.search(check):
        return None
    # A secret parameter written with "%3D" or a full-width "=" / "?" (#595)
    # is only found once decoded: mask the whole value.
    decoded = unicodedata.normalize("NFKC", urllib.parse.unquote(redacted))
    if any(decoded[s:e] != _CUT for s, e in _secret_param_spans(decoded)):
        return None
    return redacted


def _redact_setting_url(value: str) -> str:
    cut = _cut_setting_text(value)
    return _SECRET_MASK if cut is None else cut.replace(_CUT, _SECRET_MASK).replace(_CUT_USER, _SECRET_MASK)


def _mask_in_secret_spot(value: str) -> bool:
    """A literal mask sits where GET would cut a secret: it is a copied
    placeholder, not a value (#601 F5, #595 item 5)."""
    # A value masked whole has no partial GET form to copy a mask from, and
    # a stored secret may itself hold "********" (#599 N2).
    cut = _cut_setting_text(value)
    return cut is not None and cut.count(_SECRET_MASK) < value.count(_SECRET_MASK)


def _mask_setting_value(value: Any, secret: bool = False) -> Any:
    """GET form of one settings.json value (#570): any value under a secret
    key at any depth becomes the mask, and URL userinfo in every string is
    replaced by it."""
    if secret and value is not None:
        return _mask(value)
    if isinstance(value, dict):
        return {k: _mask_setting_value(v, _is_secret_setting_key(str(k))) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_setting_value(v) for v in value]
    if isinstance(value, str):
        return _redact_setting_url(value)
    return value


def _mask_secret_settings(settings: dict) -> dict:
    """Mask settings.json values by the secret-name rule, recursively."""
    return _mask_setting_value(settings)


_MISSING = object()


_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443, "ftp": 21}
_SCHEMELESS_HOST_PORT_RE = re.compile(r"[A-Za-z0-9.-]+:\d+(?:[/?#]\S*)?")
_URL_AUTHORITY_RE = re.compile(r"(?:[A-Za-z][A-Za-z0-9+.-]*:)?//([^/?#]*)")
# Parsers disagree on these in an authority ("a\\@b": urlsplit reads host b,
# urllib3 reads a), so such a URL is compared by its raw text (#645).
_URL_AUTHORITY_UNSAFE_RE = re.compile(r"[\\\x00-\x20\x7f-\x9f]")


def _url_origin(value: Any) -> Any:
    """(scheme, host, port) of a URL-like string, else None (#641, #645).
    Forms the parsers may read differently, and web-scheme URLs with no
    "//" ("https:host"), are compared by their raw text."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if _SCHEMELESS_HOST_PORT_RE.fullmatch(text):
        text = "//" + text  # "host:8080/x"
    authority = _URL_AUTHORITY_RE.match(text)
    if authority and _URL_AUTHORITY_UNSAFE_RE.search(authority.group(1)):
        return ("raw", text)
    try:
        parts = urllib.parse.urlsplit(text)
        scheme = parts.scheme.lower()
        if parts.netloc:
            return (scheme, parts.hostname, parts.port or _DEFAULT_PORTS.get(scheme))
    except ValueError:
        return ("raw", text)  # an unparsable port
    return ("raw", text) if scheme in _DEFAULT_PORTS else None


def _url_origins(value: Any) -> List[Any]:
    """Origins of every URL in ``value`` at any depth (#645)."""
    if isinstance(value, dict):
        return [o for v in value.values() for o in _url_origins(v)]
    if isinstance(value, list):
        return [o for v in value for o in _url_origins(v)]
    origin = _url_origin(value)
    return [] if origin is None else [origin]


def _lost_origin(before: Any, after: Any) -> bool:
    """A string where ``before`` held a URL now holds text with no origin,
    such as a schemeless "evil.invalid/v1" (#657): that is a moved URL too.
    An emptied value or an unchanged list entry is not."""
    if isinstance(after, dict):
        base = before if isinstance(before, dict) else {}
        return any(_lost_origin(base.get(k, _MISSING), v) for k, v in after.items())
    if isinstance(after, list):
        return any(_lost_origin(before, v) for v in after
                   if not (isinstance(before, list) and v in before))
    return (isinstance(after, str) and bool(after.strip()) and _url_origin(after) is None
            and bool(_url_origins(before)))


def _carries_secret(key: Any, value: Any) -> bool:
    return value is not _MISSING and _mask_setting_value(value, _is_secret_setting_key(str(key))) != value


def _name_group(key: Any) -> str:
    return next((w for w in re.split(r"[^a-z0-9]+", str(key).lower()) if w), "")


def _check_url_origins(posted: dict, out: dict, base: dict, top: bool) -> None:
    """#641/#645: a stored credential kept (by a mask, or at the top level
    by leaving it out of the POST) must not stay beside a URL that moved to
    another scheme, host or port. In a nested object every sibling is
    related; at the top level a moved URL relates to keys sharing its first
    name word ("ai_base_url", "ai_api_key"), or to every key when no key of
    its group holds a secret and it brings none of its own."""
    merged = {**base, **out} if top else out
    kept = [k for k in merged if _carries_secret(k, base.get(k, _MISSING))
            and (_SECRET_MASK in json.dumps(posted[k]) if k in posted else top)]
    if not kept:
        return
    for m, v in out.items():
        before = _url_origins(base.get(m, _MISSING))
        if all(o in before for o in _url_origins(v)) and not _lost_origin(base.get(m, _MISSING), v):
            continue
        group = _name_group(m)
        if top:
            own = _carries_secret(m, v) or _carries_secret(m, base.get(m, _MISSING)) or any(
                k != m and _name_group(k) == group and _carries_secret(k, merged[k]) for k in merged)
            related = [k for k in kept if k != m and (_name_group(k) == group or not own)]
        else:
            related = [k for k in kept if k != m]
        if related:
            raise ValueError("a URL's host, scheme or port changed; re-enter its credential in full")


def _restore_masked_setting(posted: Any, stored: Any, secret: bool = False, top: bool = False) -> Any:
    """POST inverse of _mask_setting_value: wherever ``posted`` is exactly
    what GET returned for ``stored``, keep ``stored`` (#522, #570). A mask
    with nothing stored behind it resolves to _MISSING (the key is dropped).
    ``top`` marks the settings object itself, which POST merges into the
    stored one, so a key left out keeps its stored value."""
    if secret and posted == _SECRET_MASK:
        if stored is _MISSING:
            # A mask under a renamed or new key has no secret behind it (#601 F5).
            raise ValueError("a masked value has no stored secret; re-enter the secret in full")
        return stored
    if isinstance(posted, dict):
        if stored is not _MISSING and not isinstance(stored, dict) and _SECRET_MASK in json.dumps(posted):
            # An object posted over a stored scalar or list has no stored
            # entries to restore a mask from (#599).
            raise ValueError("a masked value was edited; re-enter the secret in full")
        base = stored if isinstance(stored, dict) else {}
        out = {}
        for k, v in posted.items():
            restored = _restore_masked_setting(v, base.get(k, _MISSING), _is_secret_setting_key(str(k)))
            if restored is not _MISSING:
                out[k] = restored
        _check_url_origins(posted, out, base, top)
        return out
    if isinstance(posted, list):
        # Entries are matched by identity, not position (#585): a posted entry
        # equal to the GET form of a stored entry is that entry. A mask in any
        # other entry cannot be tied to a stored secret, so it is refused.
        base = stored if isinstance(stored, list) else []
        masked_base = [_mask_setting_value(b) for b in base]
        if posted == masked_base:
            return list(base)  # unchanged round trip
        unclaimed = list(range(len(base)))
        out_list = []
        for i, v in enumerate(posted):
            candidates = [j for j in sorted(unclaimed, key=lambda j: j != i) if masked_base[j] == v]
            if len({json.dumps(base[j], sort_keys=True) for j in candidates}) > 1:
                # Stored entries that differ only in masked parts (#593 QA
                # F2): which one the client means is unknowable.
                raise ValueError("a masked list entry matches several stored entries; re-enter it")
            match = candidates[0] if candidates else None
            if match is not None:
                unclaimed.remove(match)
                out_list.append(base[match])
            elif _SECRET_MASK in json.dumps(v):
                raise ValueError("a masked value in a list entry does not match a stored entry; re-enter it")
            else:
                out_list.append(v)
        return out_list
    if isinstance(posted, str) and posted != stored:
        if isinstance(stored, str) and posted == _redact_setting_url(stored):
            return stored
        if _SECRET_MASK in posted and (
                secret or posted == _SECRET_MASK or _mask_in_secret_spot(posted)
                or (stored is not _MISSING and _mask_setting_value(stored) != stored)):
            # Edited around a mask, a mask posted for a non-string value
            # (#599 N3), or a mask moved to another key (#595 item 5, #601
            # F5): saving it would store the mask instead of the secret. A
            # literal mask in a value with no secret is kept (#601 F4).
            raise ValueError("a masked value was edited; re-enter the secret in full")
    return posted


def _decode_env_value(raw: str) -> str:
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
        inner = raw[1:-1]
        if raw[0] == '"':
            return (
                inner
                .replace("\\n", "\n")
                .replace("\\r", "\r")
                .replace('\\"', '"')
                .replace("\\\\", "\\")
            )
        return inner
    return raw


def _format_env_value(value: str) -> str:
    value = str(value or "")
    if value == "":
        return ""
    needs_quotes = (
        value != value.strip()
        or any(ch in value for ch in (" ", "\t", "#", '"', "'", "\\", "\n", "\r"))
    )
    if not needs_quotes:
        return value
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r")
    return f'"{escaped}"'


def _parse_env_text(text: str) -> Tuple[List[Dict[str, Any]], Dict[str, str]]:
    entries: List[Dict[str, Any]] = []
    values: Dict[str, str] = {}
    section = "General"
    previous_blank = True
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            entries.append({"type": "blank", "raw": raw_line})
            previous_blank = True
            continue
        if stripped.startswith("#"):
            comment = stripped.lstrip("#").strip()
            if comment and previous_blank:
                section = comment
            entries.append({"type": "comment", "raw": raw_line, "section": section})
            previous_blank = False
            continue
        candidate = stripped[7:].strip() if stripped.startswith("export ") else stripped
        if "=" not in candidate:
            entries.append({"type": "raw", "raw": raw_line})
            previous_blank = False
            continue
        key, raw_value = candidate.split("=", 1)
        key = key.strip()
        if not _ENV_NAME_RE.match(key):
            entries.append({"type": "raw", "raw": raw_line})
            previous_blank = False
            continue
        value = _decode_env_value(raw_value)
        values[key] = value
        entries.append({"type": "var", "raw": raw_line, "key": key, "value": value, "section": section})
        previous_blank = False
    return entries, values


def _read_text_if_exists(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except Exception:
        return ""


def _env_example_text() -> str:
    return _read_text_if_exists(_ENV_EXAMPLE_FILE) or _FALLBACK_ENV_TEMPLATE


_SETTING_METADATA: Dict[str, Dict[str, Any]] = {
    # 1. System & Environment
    "PUID": {
        "section": "System & Environment",
        "default": "1000",
        "description": "User ID for container file ownership and execution permissions",
        "secret": False,
        "editable": True,
        "restart_required": True,
        "type": "string",
    },
    "PGID": {
        "section": "System & Environment",
        "default": "1000",
        "description": "Group ID for container file ownership and execution permissions",
        "secret": False,
        "editable": True,
        "restart_required": True,
        "type": "string",
    },
    "TZ": {
        "section": "System & Environment",
        "default": "UTC",
        "description": "Timezone for scheduled jobs, logs, and timestamp formatting",
        "secret": False,
        "editable": True,
        "restart_required": True,
        "type": "string",
    },
    "WEBCONTROL_PORT": {
        "section": "System & Environment",
        "default": "8337",
        "description": "HTTP port published by Beets Web Manager UI and API",
        "secret": False,
        "editable": True,
        "restart_required": True,
        "type": "integer",
    },
    "DEMO_MODE": {
        "section": "System & Environment",
        "default": "0",
        "description": "Run in synthetic demo mode with simulated music data",
        "secret": False,
        "editable": True,
        "restart_required": True,
        "type": "boolean",
    },
    "BEETS_LOG": {
        "section": "System & Environment",
        "default": "/config/beet.log",
        "container_path": "/config/beet.log",
        "description": "Destination file for Beets engine execution logs",
        "secret": False,
        "editable": False,
        "restart_required": True,
        "type": "string",
    },
    "BEETS_LONG_OPERATION_MAX_SECONDS": {
        "section": "System & Environment",
        "default": "600",
        "description": "Maximum execution window for long background operations before timeout",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "integer",
    },
    "BEETS_LONG_OPERATION_POLL_SECONDS": {
        "section": "System & Environment",
        "default": "5",
        "description": "Status polling interval in seconds for background jobs",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "integer",
    },

    # 2. Authentication & Security
    "BEETS_WEB_USERNAME": {
        "section": "Authentication & Security",
        "default": "admin",
        "description": "Username for browser login and basic authentication",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "string",
    },
    "BEETS_WEB_PASSWORD": {
        "section": "Authentication & Security",
        "default": None,
        "description": "Password for browser login (stored securely as a one-way hash). Change it in Settings > Account.",
        "secret": True,
        # #977: managed only by /api/setup/account, never the env editor.
        "editable": False,
        "revealable": False,
        "restart_required": False,
        "type": "password",
    },
    "BEETS_WEB_AUTH_TOKEN": {
        "section": "Authentication & Security",
        "default": None,
        "description": "Bearer token for API, webhooks, and headless script clients. Rotate it with Regenerate API token above, which asks for the current password.",
        "secret": True,
        # Writable only by /api/setup/auth-token/regenerate (password re-auth);
        # setup_save_env refuses it and GET reports editable: false.
        "editable": True,
        "revealable": True,
        "restart_required": False,
        "type": "secret",
    },
    "BEETS_WEB_AUTH_DISABLED": {
        "section": "Authentication & Security",
        "default": "0",
        "description": "Disable all authentication (1 = disabled, 0 = enabled)",
        "secret": False,
        "editable": True,
        "restart_required": True,
        "type": "boolean",
    },
    "BEETS_TRUSTED_PROXIES": {
        "section": "Authentication & Security",
        "default": "",
        "description": "Trusted reverse proxy CIDR ranges (comma-separated)",
        "secret": False,
        "editable": True,
        "restart_required": True,
        "type": "string",
    },
    "BEETS_WEB_SESSION_COOKIE_SECURE": {
        "section": "Authentication & Security",
        "default": "0",
        "description": "Require HTTPS for session cookies (1 = secure HTTPS-only, 0 = standard)",
        "secret": False,
        "editable": True,
        "restart_required": True,
        "type": "boolean",
    },
    "BEETS_OUTBOUND_TIMEOUT_SECONDS": {
        "section": "Authentication & Security",
        "default": "20",
        "description": "Outbound HTTP request timeout in seconds",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "integer",
    },
    "BEETS_OUTBOUND_MAX_REDIRECTS": {
        "section": "Authentication & Security",
        "default": "5",
        "description": "Maximum permitted HTTP redirects for external fetches",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "integer",
    },
    "BEETS_OUTBOUND_MAX_RESPONSE_BYTES": {
        "section": "Authentication & Security",
        "default": "20971520",
        "description": "Maximum response payload size in bytes for outbound requests",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "integer",
    },
    "BEETS_OUTBOUND_ALLOWLIST": {
        "section": "Authentication & Security",
        "default": "127.0.0.1:8337,localhost:8337",
        "description": (
            "Operator-only (set in Docker Compose). Extra local-network endpoints the app may contact, as "
            "exact host:port, IP:port, CIDR:port or [IPv6]:port entries. Public internet addresses need no "
            "entry, and each service's own configured URL (PLEX_URL, LIDARR_URL, SLSKD_URL, ...) is trusted "
            "for that service when it is a private LAN, CGNAT or IPv6 ULA address."
        ),
        "secret": False,
        "editable": False,
        "restart_required": False,
        "type": "string",
    },

    # 3. AI & LLM Services (all optional: matching and import never need AI, C5)
    "OPENAI_API_KEY": {
        "section": "AI & LLM Services",
        "default": None,
        "description": "Optional. OpenAI API key for supplemental AI ranking of match candidates",
        "secret": True,
        "editable": True,
        "revealable": True,
        "restart_required": False,
        "type": "secret",
    },
    "OPENROUTER_API_KEY": {
        "section": "AI & LLM Services",
        "default": None,
        "description": "Optional. OpenRouter API key for supplemental AI ranking",
        "secret": True,
        "editable": True,
        "revealable": True,
        "restart_required": False,
        "type": "secret",
    },
    "AI_API_KEY": {
        "section": "AI & LLM Services",
        "default": None,
        "description": "Optional. API key for a custom OpenAI-compatible endpoint",
        "secret": True,
        "editable": True,
        "revealable": True,
        "restart_required": False,
        "type": "secret",
    },
    "AI_BASE_URL": {
        "section": "AI & LLM Services",
        "default": "https://api.openai.com/v1",
        "description": "Base endpoint URL for AI model requests",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "string",
    },
    "AI_MODEL": {
        "section": "AI & LLM Services",
        "default": "gpt-4o-mini",
        "description": "Optional. AI model used for supplemental candidate ranking",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "string",
    },

    # 4. Beets Core & Engine
    "BEETS_CONFIG": {
        "section": "Beets Core & Engine",
        "default": "/config/config.yaml",
        "container_path": "/config/config.yaml",
        "description": "Container path to authoritative Beets YAML configuration",
        "secret": False,
        "editable": False,
        "restart_required": True,
        "type": "string",
    },
    "BEETS_LIBRARY": {
        "section": "Beets Core & Engine",
        "default": None,
        "container_path": "/config/musiclibrary.blb",
        "description": "Deprecated: Web Manager never opens the Beets library database. Kept only for reference; it will be removed.",
        "secret": False,
        "editable": False,
        "deprecated": True,
        "restart_required": True,
        "type": "string",
    },

    # 5. Storage & Paths
    "MUSIC_PATH": {
        "section": "Storage & Paths",
        "default": None,
        "container_path": "/music",
        "description": "Music library storage directory (mounted into container at /music)",
        "secret": False,
        "editable": False,
        "restart_required": True,
        "type": "string",
    },
    "DOWNLOADS_PATH": {
        "section": "Storage & Paths",
        "default": None,
        "container_path": "/downloads",
        "description": "Incoming downloads directory (mounted into container at /downloads)",
        "secret": False,
        "editable": False,
        "restart_required": True,
        "type": "string",
    },
    "BEETS_CONFIG_PATH": {
        "section": "Storage & Paths",
        "default": None,
        "container_path": "/config",
        "description": "Beets configuration directory (mounted into container at /config)",
        "secret": False,
        "editable": False,
        "restart_required": True,
        "type": "string",
    },
    "WEB_MANAGER_DATA_PATH": {
        "section": "Storage & Paths",
        "default": None,
        "container_path": "/web-manager-data",
        "description": "Web Manager persistent state directory (mounted at /web-manager-data)",
        "secret": False,
        "editable": False,
        "restart_required": True,
        "type": "string",
    },
    "IMPORT_REVIEW_QUARANTINE_DIR": {
        "section": "Storage & Paths",
        "default": None,
        "description": "Quarantine storage path for ambiguous or conflicting import files. When blank, the code picks a folder named import_review_quarantine",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "string",
    },
    "MUSIC_FORMAT_QUARANTINE_DIR": {
        "section": "Storage & Paths",
        "default": "/config/music_format_quarantine",
        "container_path": "/config/music_format_quarantine",
        "description": "Quarantine storage path for displaced lower-quality audio formats",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "string",
    },

    # 6. Music Services & Metadata
    "ACOUSTID_API_KEY": {
        "section": "Music Services & Metadata",
        "default": None,
        "description": "AcoustID application API key (acoustid.org/new-application) used for fingerprint lookups",
        "secret": True,
        "editable": True,
        "revealable": True,
        "restart_required": False,
        "type": "secret",
    },
    "ACOUSTID_USER_KEY": {
        "section": "Music Services & Metadata",
        "default": None,
        "description": "AcoustID user API key (your account page) used only for fingerprint submissions",
        "secret": True,
        "editable": True,
        "revealable": True,
        "restart_required": False,
        "type": "secret",
    },
    "DISCOGS_TOKEN": {
        "section": "Music Services & Metadata",
        "default": None,
        "description": "Discogs personal access token for artwork & releases",
        "secret": True,
        "editable": True,
        "revealable": True,
        "restart_required": False,
        "type": "secret",
    },
    "LISTENBRAINZ_TOKEN": {
        "section": "Music Services & Metadata",
        "default": None,
        "description": "ListenBrainz user token for scrobbling and history syncing",
        "secret": True,
        "editable": True,
        "revealable": True,
        "restart_required": False,
        "type": "secret",
    },
    "WIKIMEDIA_CONTACT": {
        "section": "Music Services & Metadata",
        "default": None,
        "description": "Optional contact (URL or email) added to the User-Agent for Wikimedia artist-photo lookups. Empty sends nothing identifying (about 10 requests/min); set, Wikimedia allows about 200/min",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "string",
    },
    "ARTIST_PHOTO_SERVE_VERIFIED_ONLY": {
        "section": "Music Services & Metadata",
        "default": "auto",
        "description": "auto (default): an existing install keeps its old artist photos until the artist-photo backfill has checked every Library artist, then shows only photos verified by Artist MBID. true: verified photos only, now",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "string",
    },
    "SPOTIFY_CLIENT_ID": {
        "section": "Music Services & Metadata",
        "default": "",
        "description": "Spotify Developer Application Client ID for playlist queries",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "string",
    },
    "SPOTIFY_CLIENT_SECRET": {
        "section": "Music Services & Metadata",
        "default": None,
        "description": "Spotify Developer Application Client Secret",
        "secret": True,
        "editable": True,
        "revealable": True,
        "restart_required": False,
        "type": "secret",
    },

    # 7. Media Server Integrations
    "PLEX_URL": {
        "section": "Media Server Integrations",
        "default": "",
        "description": "Plex Media Server URL (e.g. http://plex:32400)",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "string",
    },
    "PLEX_TOKEN": {
        "section": "Media Server Integrations",
        "default": None,
        "description": "Plex authentication token (X-Plex-Token)",
        "secret": True,
        "editable": True,
        "revealable": True,
        "restart_required": False,
        "type": "secret",
    },
    "PLEX_MUSIC_SECTION": {
        "section": "Media Server Integrations",
        "default": "",
        "description": "Plex Music library section name or section key",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "string",
    },
    "LIDARR_URL": {
        "section": "Media Server Integrations",
        "default": "http://lidarr:8686",
        "description": "Lidarr server URL (e.g. http://lidarr:8686)",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "string",
    },
    "LIDARR_API_KEY": {
        "section": "Media Server Integrations",
        "default": None,
        "description": "Lidarr API key for wanted albums and artist sync",
        "secret": True,
        "editable": True,
        "revealable": True,
        "restart_required": False,
        "type": "secret",
    },
    "SLSKD_URL": {
        "section": "Media Server Integrations",
        "default": "http://slskd:5030",
        "description": "Soulseek / slskd daemon URL (e.g. http://slskd:5030)",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "string",
    },
    "SLSKD_API_KEY": {
        "section": "Media Server Integrations",
        "default": None,
        "description": "Soulseek / slskd API key for automated acquisition",
        "secret": True,
        "editable": True,
        "revealable": True,
        "restart_required": False,
        "type": "secret",
    },
    "QBITTORRENT_URL": {
        "section": "Media Server Integrations",
        "default": "",
        "description": "qBittorrent WebUI URL for torrent management (e.g. http://qbittorrent:8080)",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "string",
    },
    "QBITTORRENT_USERNAME": {
        "section": "Media Server Integrations",
        "default": "",
        "description": "qBittorrent WebUI authentication username",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "string",
    },
    "QBITTORRENT_PASSWORD": {
        "section": "Media Server Integrations",
        "default": None,
        "description": "qBittorrent WebUI authentication password",
        "secret": True,
        "editable": True,
        "revealable": True,
        "restart_required": False,
        "type": "secret",
    },
    "QBITTORRENT_CATEGORY": {
        "section": "Media Server Integrations",
        "default": "music",
        "description": "qBittorrent download category assigned to music downloads",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "string",
    },

    "LIBRARY_SNAPSHOT_AUTO": {
        "section": "System & Environment",
        "default": "1",
        "description": "Keep the Library snapshot current automatically: a full walk of the music folder once a day, an hourly check of the top-level folder dates and a Lidarr import-history poll. Changes Web Manager makes are applied either way",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "boolean",
    },
    "LIBRARY_SNAPSHOT_FULL_TIME": {
        "section": "System & Environment",
        "default": "04:00",
        "description": "Server-local time (HH:MM) of the daily full walk of the music folder",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "string",
    },
    "LIBRARY_SNAPSHOT_DEFER_MAX_HOURS": {
        "section": "System & Environment",
        "default": "3",
        "description": "Hours a due full walk waits for a running import, Clean All or Find Music build before it runs anyway",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "integer",
    },
    "LIBRARY_SNAPSHOT_FOLDER_CHECK_MINUTES": {
        "section": "System & Environment",
        "default": "60",
        "description": "Minutes between checks of the top-level music folder dates (0 turns the check off)",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "integer",
    },
    "LIBRARY_SNAPSHOT_LIDARR_POLL_MINUTES": {
        "section": "System & Environment",
        "default": "5",
        "description": "Minutes between reads of Lidarr's import history (0 turns them off)",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "integer",
    },

    # 8. Playlists & Download Providers
    "PLAYLIST_AUTO_SYNC": {
        "section": "Playlists & Download Providers",
        "default": "0",
        "description": "Enable automated background playlist acquisition and sync",
        "secret": False,
        "editable": True,
        "restart_required": True,
        "type": "boolean",
    },
    "PLAYLIST_AUTO_SYNC_INTERVAL": {
        "section": "Playlists & Download Providers",
        "default": "300",
        "description": "Background playlist synchronization interval in seconds",
        "secret": False,
        "editable": True,
        "restart_required": True,
        "type": "integer",
    },
    "PLAYLIST_DOWNLOAD_METHODS": {
        "section": "Playlists & Download Providers",
        "default": "slskd,ytdlp,soundcloud",
        "description": "Priority order of acquisition providers for missing tracks. SpotiFLAC is opt-in: add spotiflac to use it",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "string",
    },
    "PLAYLIST_MIN_DOWNLOAD_SECONDS": {
        "section": "Playlists & Download Providers",
        "default": "45",
        "description": "Minimum pacing delay in seconds between download requests",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "integer",
    },
    "YTDLP_JS_RUNTIMES": {
        "section": "Playlists & Download Providers",
        "default": "deno,node,quickjs",
        "description": "JavaScript runtime engines for yt-dlp signature extraction",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "string",
    },
    "SPOTIFLAC_SERVICES": {
        "section": "Playlists & Download Providers",
        "default": "tidal,qobuz,deezer,amazon,soundcloud",
        "description": "SpotiFLAC --service list in priority order: tidal, qobuz, deezer, amazon, soundcloud, apple, "
                       "youtube, youtube-music, gdstudio, pandora, or ext:<extension id>",
        "secret": False,
        "editable": True,
        "restart_required": False,
        "type": "string",
    },
}


def _detect_system_timezone() -> Optional[str]:
    tz = os.environ.get("TZ", "").strip()
    if tz:
        return tz
    for tz_file in (Path("/etc/timezone"), Path("/etc/TZ")):
        try:
            if tz_file.exists():
                content = tz_file.read_text(encoding="utf-8").strip()
                if content:
                    return content
        except Exception:
            pass
    try:
        import datetime
        dt_tz = datetime.datetime.now().astimezone().tzinfo
        if dt_tz:
            tz_name = str(dt_tz)
            if tz_name and tz_name != "None":
                return tz_name
    except Exception:
        pass
    try:
        if time.tzname and time.tzname[0]:
            return time.tzname[0]
    except Exception:
        pass
    return None


def _app_path_override(attr: str, fallback: Any) -> Any:
    """The path ``app`` exposes under ``attr`` when loaded, else ``fallback``."""
    import sys
    app_m = sys.modules.get("app")
    return getattr(app_m, attr) if app_m and hasattr(app_m, attr) else fallback


def _non_empty_file(path: Optional[Path]) -> bool:
    return bool(path and path.exists() and path.stat().st_size > 0)


# Non-secret settings with a built-in fallback:
# name -> (default reported to the UI, restart_required, noun in the override message).
_BUILTIN_SETTINGS: Dict[str, Tuple[str, bool, str]] = {
    "BEETS_WEB_USERNAME": ("admin", False, "username"),
    "PUID": ("1000", True, "value"),
    "PGID": ("1000", True, "value"),
    "TZ": ("UTC", True, "timezone"),
    "AI_BASE_URL": ("https://api.openai.com/v1", False, "value"),
    "AI_MODEL": ("gpt-4o-mini", False, "value"),
}


def _builtin_setting_fallback(name: str, persisted: Dict[str, str]) -> Tuple[str, str]:
    """(value, source) of a _BUILTIN_SETTINGS entry with no env or saved value."""
    if name in ("PUID", "PGID", "TZ"):
        runtime = None
        if name == "TZ":
            runtime = _detect_system_timezone()
        else:
            getter = getattr(os, "getuid" if name == "PUID" else "getgid", None)
            try:
                runtime = str(getter()) if getter else None
            except Exception:
                pass
        if runtime:
            return runtime, "runtime"
    if name == "AI_BASE_URL":
        # An OpenRouter-only setup calls OpenRouter, not this default (#523).
        from backend.matching_service import _ai_provider
        runtime = _ai_provider()[0]
        if runtime != _BUILTIN_SETTINGS[name][0]:
            return runtime, "runtime"
    return _BUILTIN_SETTINGS[name][0], "default"


def _saved_username(persisted_val: str) -> Optional[str]:
    user_file = _app_path_override("_PERSISTED_BROWSER_USERNAME_FILE", _PERSISTED_BROWSER_USERNAME_FILE)
    file_user = ""
    if user_file and user_file.exists():
        try:
            file_user = user_file.read_text(encoding="utf-8", errors="ignore").splitlines()[0].strip()
        except Exception:
            pass
    return file_user or persisted_val or None


def _resolve_setting_item(
    name: str,
    meta: Dict[str, Any],
    persisted: Dict[str, str],
) -> Dict[str, Any]:
    secret = bool(meta.get("secret") or _is_secret_env(name))
    default_val = meta.get("default")
    description = meta.get("description")
    editable = meta.get("editable", True)
    restart_required = bool(meta.get("restart_required", False))
    var_type = meta.get("type") or ("secret" if secret else "string")
    revealable = bool(secret and meta.get("revealable"))

    persisted_val = persisted.get(name, "").strip() if name in persisted else ""
    has_persisted = name in persisted and bool(persisted_val)
    env_val = config_layers.legacy_env_value(name).strip()

    def item(**fields: Any) -> Dict[str, Any]:
        return {
            "name": name,
            "section": meta.get("section") or "General",
            "container_path": meta.get("container_path"),
            "host_path": meta.get("host_path"),
            "runtime_has_value": bool(env_val),
            "has_value": fields["configured"],
            **fields,
        }

    # Stored-credential settings: the value is never returned, only "********".
    if name in ("BEETS_WEB_PASSWORD", "BEETS_WEB_AUTH_TOKEN"):
        is_password = name == "BEETS_WEB_PASSWORD"
        if is_password:
            has_stored = bool(
                _non_empty_file(_app_path_override("_PERSISTED_BROWSER_PASSWORD_FILE", _PERSISTED_BROWSER_PASSWORD_FILE))
                or _non_empty_file(_app_path_override("_INITIAL_BROWSER_PASSWORD_FILE", _INITIAL_BROWSER_PASSWORD_FILE))
                or has_persisted
            )
            status_message = "Stored as a one-way password hash"
        else:
            has_stored = bool(
                has_persisted
                or _non_empty_file(_app_path_override("_GENERATED_AUTH_TOKEN_FILE", _GENERATED_AUTH_TOKEN_FILE))
                or _non_empty_file(_FALLBACK_AUTH_TOKEN_FILE)
            )
            status_message = "Active (Environment)" if env_val else "Saved"
        configured = bool(env_val or has_stored)
        return item(
            secret=True,
            revealable=not is_password,
            configured=configured,
            # Neither is editable here: the password changes only via
            # /api/setup/account (#977), the token only via regenerate (#997).
            editable=False,
            restart_required=False,
            type="password" if is_password else "secret",
            value="********" if configured else "",
            effective_value=None,
            saved_value="********" if has_stored else None,
            has_saved_value=has_stored,
            is_overridden=bool(env_val and has_stored),
            default=None if is_password else default_val,
            description=(description or "Password for browser login (stored securely as a one-way hash)") if is_password else description,
            source="environment" if env_val else ("persisted" if has_stored else "not_configured"),
            status_message=status_message if configured else "Not configured",
            runtime_value="********" if env_val else "",
        )

    builtin = _BUILTIN_SETTINGS.get(name)

    # Generic secret: the value is only ever returned masked.
    if secret and not builtin:
        has_stored = has_persisted
        if name == "SLSKD_API_KEY":
            if _non_empty_file(Path(os.environ.get("SLSKD_API_KEY_FILE", "/config/slskd_api_key"))):
                has_stored = True
        configured = bool(env_val or has_stored)
        # D12: the saved file is loaded into os.environ at boot, so an env value
        # equal to the saved one that Docker did not set is the saved key.
        from_docker = bool(env_val) and (config_layers.pinned_by_boot_environment(name) or env_val != persisted_val)
        is_overridden = bool(from_docker and has_stored)
        return item(
            secret=True,
            revealable=revealable,
            configured=configured,
            editable=editable,
            restart_required=restart_required,
            type="secret",
            value=_mask(env_val or persisted_val) if configured else "",
            effective_value=None,
            # One mask value everywhere, so POST can recognise an echo (#522).
            saved_value=_SECRET_MASK if has_stored else None,
            has_saved_value=has_stored,
            is_overridden=is_overridden,
            default=default_val,
            description=description,
            source="environment" if from_docker else ("persisted" if (has_stored or env_val) else "not_configured"),
            status_message="Docker environment overrides saved key" if is_overridden else ("Configured" if configured else "Not configured"),
            runtime_value=_mask(env_val) if env_val else "",
        )

    # Plain settings: environment, then saved, then the fallback.
    saved_val = _saved_username(persisted_val) if name == "BEETS_WEB_USERNAME" else (persisted_val or None)
    noun = "value"
    if builtin:
        default_val, restart_required, noun = builtin
        var_type = "string"
    is_overridden = False
    if env_val:
        eff_val, source = env_val, "environment"
        is_overridden = bool(saved_val and saved_val != env_val)
    elif saved_val:
        eff_val, source = saved_val, "persisted"
    elif builtin:
        eff_val, source = _builtin_setting_fallback(name, persisted)
    elif default_val is not None and default_val != "":
        eff_val, source = str(default_val), "default"
    else:
        eff_val, source = "", "not_configured"

    configured = bool(eff_val)
    if is_overridden:
        status_message = f"Docker environment overrides saved {noun} ({saved_val})"
    elif source == "persisted" and restart_required:
        status_message = "Saved — restart required"
    else:
        status_message = "Active" if configured else "Not configured"
    return item(
        secret=False,
        revealable=False,
        configured=configured,
        editable=editable,
        restart_required=restart_required,
        type=var_type,
        value=eff_val,
        effective_value=eff_val,
        saved_value=saved_val,
        has_saved_value=bool(saved_val),
        is_overridden=is_overridden,
        default=default_val,
        description=description,
        source=source,
        status_message=status_message,
        runtime_value=env_val or eff_val,
    )


BEETS_LOCATION = "Beets inside Web Manager"


_LAYER_NOTES = {
    config_layers.LAYER_HOST: "Host-side Docker Compose value (bind-mount source). Shown for reference; change it in your Compose .env and recreate the stack.",
    config_layers.LAYER_DEPLOYMENT: "Set in the Compose environment: block. Change it there and recreate the container.",
    config_layers.LAYER_CONTAINER: "Container path; must match the Compose mount. Change it in the Compose environment: block and recreate the container.",
}


def _annotate_layer(key: str, entry: Dict[str, Any]) -> Dict[str, Any]:
    """Attach the configuration layer and how a change applies. Only
    application-layer keys stay editable (backend.config_layers)."""
    layer = config_layers.reported_layer(key)
    if layer in (config_layers.LAYER_APP, config_layers.LAYER_SECRET):
        apply = config_layers.APPLY_RESTART if (entry.get("restart_required") or config_layers.apply_mode(key) == config_layers.APPLY_RESTART) else config_layers.APPLY_LIVE
    elif layer == config_layers.LAYER_UNKNOWN:
        apply = config_layers.APPLY_RESTART
    else:
        apply = config_layers.APPLY_DEPLOY
    entry["layer"] = layer
    entry["apply"] = apply
    entry["restart_required"] = apply != config_layers.APPLY_LIVE
    entry["editable"] = bool(entry.get("editable", True)) and config_layers.is_saveable(key)
    note = _LAYER_NOTES.get(layer)
    if note:
        entry["layer_note"] = note
    return entry


def _env_catalog() -> Dict[str, Dict[str, Any]]:
    entries, values = _parse_env_text(_env_example_text())
    catalog: Dict[str, Dict[str, Any]] = {}
    for entry in entries:
        if entry.get("type") != "var":
            continue
        key = str(entry.get("key") or "")
        if key in _BLOCKED_ENV_NAMES:
            continue
        meta = _SETTING_METADATA.get(key, {})
        catalog[key] = {
            "name": key,
            "section": meta.get("section") or entry.get("section") or "General",
            "default": meta.get("default", values.get(key, "")),
            "secret": meta.get("secret", _is_secret_env(key)),
            "container_path": meta.get("container_path"),
            "host_path": meta.get("host_path"),
            "description": meta.get("description"),
            "editable": meta.get("editable", True),
            "restart_required": bool(meta.get("restart_required", False)),
            "type": meta.get("type") or ("secret" if meta.get("secret") else "string"),
            "revealable": bool(meta.get("secret", False) and meta.get("revealable")),
        }
        _annotate_layer(key, catalog[key])
    for key, meta in _SETTING_METADATA.items():
        if key not in catalog and key not in _BLOCKED_ENV_NAMES:
            catalog[key] = {
                "name": key,
                "section": meta.get("section") or "General",
                "default": meta.get("default", ""),
                "secret": meta.get("secret", _is_secret_env(key)),
                "container_path": meta.get("container_path"),
                "host_path": meta.get("host_path"),
                "description": meta.get("description"),
                "editable": meta.get("editable", True),
                "restart_required": bool(meta.get("restart_required", False)),
                "type": meta.get("type") or ("secret" if meta.get("secret") else "string"),
                "revealable": bool(meta.get("secret", False) and meta.get("revealable")),
            }
            _annotate_layer(key, catalog[key])
    return catalog


def _load_env_file() -> Tuple[List[Dict[str, Any]], Dict[str, str], bool]:
    text = _read_text_if_exists(_SETUP_ENV_FILE)
    if not text:
        return [], {}, False
    entries, values = _parse_env_text(text)
    return entries, values, True


_URL_DISPLAY_FIELDS = ("value", "effective_value", "saved_value", "runtime_value", "default")


def _is_url_setting(name: str) -> bool:
    """URL-valued settings (PLEX_URL, AI_BASE_URL, ...). The
    catalog has no URL type, so the *_URL naming convention is the marker."""
    return name.endswith("_URL")


def _url_needs_redaction(value: str) -> bool:
    """Userinfo, a query or a fragment can each hold a credential, and
    redact_url_userinfo removes all three."""
    return config_layers.url_has_userinfo(value) or "?" in value or "#" in value


def _redact_url_setting(name: str, item: Dict[str, Any], raw_values: Iterable[str]) -> None:
    """#183 F1 / #208: never return user:pass@ or a query string of a URL
    setting from GET /api/setup/env, in any field, status_message included."""
    if not _is_url_setting(name):
        return
    for field in _URL_DISPLAY_FIELDS:
        value = item.get(field)
        if isinstance(value, str) and _url_needs_redaction(value):
            item[field] = config_layers.redact_url_userinfo(value)
    message = item.get("status_message")
    if isinstance(message, str):
        for raw in raw_values:
            if raw and _url_needs_redaction(raw):
                message = message.replace(raw, config_layers.redact_url_userinfo(raw))
        item["status_message"] = message


def _is_redacted_url_echo(name: str, value: str, stored: Iterable[str]) -> bool:
    """True when a saved URL setting is just the redacted form GET returned
    for a stored credentialed URL; saving it must keep the stored value."""
    if not _is_url_setting(name):
        return False
    return any(
        raw and raw != value and _url_needs_redaction(raw)
        and value == config_layers.redact_url_userinfo(raw)
        for raw in stored
    )


def _setup_env_payload(extra: Dict[str, Any] | None = None) -> Dict[str, Any]:
    catalog = _env_catalog()
    _, persisted, exists = _load_env_file()
    names = list(catalog.keys())
    for key in persisted:
        if key not in catalog and _ENV_NAME_RE.match(key) and key not in _BLOCKED_ENV_NAMES:
            meta = _SETTING_METADATA.get(key, {})
            catalog[key] = {
                "name": key,
                "section": meta.get("section") or "Custom",
                "default": meta.get("default", ""),
                "secret": meta.get("secret", _is_secret_env(key)),
                "container_path": meta.get("container_path"),
                "host_path": meta.get("host_path"),
                "description": meta.get("description"),
                "editable": meta.get("editable", True),
                "restart_required": bool(meta.get("restart_required", False)),
                "type": meta.get("type") or ("secret" if meta.get("secret") else "string"),
                "revealable": bool(meta.get("secret", False) and meta.get("revealable")),
            }
            _annotate_layer(key, catalog[key])
            names.append(key)
    variables = []
    for name in names:
        meta = catalog[name]
        var_item = _resolve_setting_item(name, meta, persisted)
        _redact_url_setting(name, var_item, (persisted.get(name, "").strip(), config_layers.legacy_env_value(name).strip()))
        for field in ("layer", "apply", "layer_note"):
            if field in meta:
                var_item[field] = meta[field]
        var_item["restart_required"] = bool(meta.get("restart_required"))
        if not meta.get("editable", True):
            var_item["editable"] = False
        variables.append(var_item)
    payload: Dict[str, Any] = {
        "ok": True,
        "env_file": _SETUP_ENV_FILE.name,  # the file name only, never the container path (#183)
        "exists": exists,
        "example_file": str(_ENV_EXAMPLE_FILE),
        "restart_required_after_save": True,
        "variables": variables,
        "migration": config_layers.read_migration_report(_SETUP_ENV_FILE),
    }
    if extra:
        payload.update(extra)
    return payload


def _config_overview_payload() -> Dict[str, Any]:
    """Read-only Configuration Overview (#753 D1): one row per user-relevant
    setting showing its effective source/layer, whether a change needs a
    restart, whether it is operator-only, and a REDACTED value status.

    The key set is driven by backend.config_layers (APP_KEYS, SECRET_KEYS,
    OPERATOR_KEYS) plus the documented env names from the .env.example catalog
    and anything already persisted -- never a second hand-maintained list.
    Every value is resolved and masked by the same
    _resolve_setting_item()/_redact_url_setting() path GET /api/setup/env
    uses, so this endpoint adds no new secret-handling path. As defence in
    depth it also never emits a value for a host/deployment/container-layer
    key (those can be host bind-mount sources or container paths); secrets
    stay masked.
    """
    catalog = _env_catalog()
    _, persisted, _ = _load_env_file()
    names = (
        set(catalog)
        | set(persisted)
        | set(config_layers.APP_KEYS)
        | set(config_layers.SECRET_KEYS)
        | set(config_layers.OPERATOR_KEYS)
    )
    names = {n for n in names if _ENV_NAME_RE.match(n) and n not in _BLOCKED_ENV_NAMES}

    rows: List[Dict[str, Any]] = []
    for name in sorted(names):
        meta = catalog.get(name)
        if meta is None:
            sm = _SETTING_METADATA.get(name, {})
            secret = bool(sm.get("secret", _is_secret_env(name) or config_layers.is_secret_name(name)))
            meta = {
                "name": name,
                "section": sm.get("section") or "Other",
                "default": sm.get("default", ""),
                "secret": secret,
                "container_path": sm.get("container_path"),
                "host_path": sm.get("host_path"),
                "description": sm.get("description"),
                "editable": sm.get("editable", True),
                "restart_required": bool(sm.get("restart_required", False)),
                "type": sm.get("type") or ("secret" if secret else "string"),
                "revealable": bool(sm.get("secret", False) and sm.get("revealable")),
            }
            _annotate_layer(name, meta)

        item = _resolve_setting_item(name, meta, persisted)
        _redact_url_setting(
            name,
            item,
            (persisted.get(name, "").strip(), config_layers.legacy_env_value(name).strip()),
        )
        layer = meta.get("layer") or config_layers.reported_layer(name)
        configured = bool(item.get("configured"))
        value = item.get("value")
        status_message = item.get("status_message")
        # Defence in depth: a host/deployment/container value can be a host
        # bind-mount source or a container path -- report presence only, and
        # drop status_message too (the "Docker environment overrides saved
        # <noun> (<saved_val>)" override branch embeds that value verbatim, so
        # for a host key like MUSIC_PATH it would otherwise echo a host path).
        if layer in (config_layers.LAYER_HOST, config_layers.LAYER_DEPLOYMENT, config_layers.LAYER_CONTAINER):
            value = None
            status_message = None
        rows.append({
            "name": name,
            "section": item.get("section") or meta.get("section") or "Other",
            "layer": layer,
            "source": item.get("source"),
            "apply": meta.get("apply") or config_layers.apply_mode(name),
            "restart_required": bool(meta.get("restart_required") or item.get("restart_required")),
            "operator": name in config_layers.OPERATOR_KEYS,
            "secret": bool(item.get("secret")),
            "configured": configured,
            "missing": not configured,
            "value": value,
            "status_message": status_message,
        })
    return {"ok": True, "settings": rows}


def _resolve_secret_effective_value(name: str) -> Optional[str]:
    """Return the actual effective plaintext for a revealable secret setting,
    using the exact same source precedence _resolve_setting_item() already
    uses for that setting's `source`/`configured` fields (non-empty process
    environment > persisted configuration > other supported secret store) --
    never a second, independent resolution path. Returns None when the
    setting is not a secret, is not marked `revealable` in
    _SETTING_METADATA, or has no effective value right now.

    This function is intentionally never called by _setup_env_payload() (or
    anything it calls) -- /api/setup/env must keep returning masked values
    only. It exists solely for the narrowly-scoped POST
    /api/setup/env/<name>/reveal endpoint below.
    """
    meta = _SETTING_METADATA.get(name)
    if not meta or not meta.get("secret") or not meta.get("revealable"):
        return None

    env_val = os.environ.get(name, "").strip()
    if env_val:
        return env_val

    _, persisted, _ = _load_env_file()
    persisted_val = persisted.get(name, "").strip()
    if persisted_val:
        return persisted_val

    if name == "BEETS_WEB_AUTH_TOKEN":
        token_file = _GENERATED_AUTH_TOKEN_FILE
        try:
            import sys
            app_m = sys.modules.get("app")
            if app_m and hasattr(app_m, "_GENERATED_AUTH_TOKEN_FILE"):
                token_file = getattr(app_m, "_GENERATED_AUTH_TOKEN_FILE")
        except Exception:
            pass
        for candidate in (token_file, _FALLBACK_AUTH_TOKEN_FILE):
            try:
                if candidate and candidate.exists():
                    val = candidate.read_text(encoding="utf-8").strip()
                    if val:
                        return val
            except Exception:
                pass
        return None

    if name == "SLSKD_API_KEY":
        slskd_key_file = Path(os.environ.get("SLSKD_API_KEY_FILE", "/config/slskd_api_key"))
        try:
            if slskd_key_file.exists():
                val = slskd_key_file.read_text(encoding="utf-8").strip()
                if val:
                    return val
        except Exception:
            pass
        return None

    return persisted_val or None


def _write_env_file(updates: Dict[str, str], clear: List[str]) -> str:
    catalog = _env_catalog()
    entries, persisted, exists = _load_env_file()
    editable = set(catalog.keys()) | set(persisted.keys()) | set(_SETTING_METADATA.keys())

    def _reject_if_not_editable(key: str) -> None:
        if key in _ACCOUNT_MANAGED_ENV_NAMES:
            raise ValueError(ACCOUNT_MANAGED_PASSWORD_MESSAGE)
        if key in _BLOCKED_ENV_NAMES or not _ENV_NAME_RE.match(key) or key not in editable:
            raise ValueError(f"{key} is not an editable setup environment variable")
        # Only application-layer keys may be saved (backend.config_layers):
        # host-side Compose values, Compose-pinned deployment values,
        # container paths and dead keys can never take effect from here.
        if not config_layers.is_saveable(key):
            layer = config_layers.reported_layer(key)
            raise ValueError(
                f"{key} cannot be changed from this application -- it is a {layer} setting "
                "(set it in Docker Compose and recreate the container)"
            )
        # A name can be a recognized/allowed key (above) while still being
        # explicitly non-editable through this UI/API -- e.g.
        # BEETS_CONFIG_PATH/MUSIC_PATH/DOWNLOADS_PATH/WEB_MANAGER_DATA_PATH
        # exist only as docker-compose.yml's own host-side bind-mount
        # interpolation and are never forwarded into this container, so
        # writing a "new value" for one here could never have any real
        # effect -- reject it instead of silently accepting a no-op write
        # and reporting success.
        if _SETTING_METADATA.get(key, {}).get("editable", True) is False:
            raise ValueError(f"{key} cannot be changed from this application -- it is a host-side deployment setting")
        # Docker/Compose set it at boot: it overrides a saved value at every
        # restart, so a save would apply now and silently revert later.
        if config_layers.pinned_by_boot_environment(key):
            raise ValueError(
                f"{key} is set in the Docker/Compose environment, which overrides a saved value at every "
                "restart -- change it there and recreate the container"
            )

    for key, value in list(updates.items()):
        _reject_if_not_editable(key)
        if "\n" in value or "\r" in value:
            raise ValueError(f"{key} cannot contain newlines")
        if len(value) > 4096:
            raise ValueError(f"{key} is too long")
        if key == "SPOTIFLAC_SERVICES":
            # #340: these become spotiflac argv; refuse options and unknown names.
            from backend.security import parse_spotiflac_services
            parse_spotiflac_services(value)
        if key == "PLEX_URL" and value.strip():
            # The token is a setting of its own (PLEX_TOKEN, sent as a header);
            # a URL carrying credentials or a ?X-Plex-Token= query would be
            # echoed by status APIs and break every request path built on it.
            # The constant message never echoes the value.
            try:
                parts = urllib.parse.urlparse(value.strip())
                port = parts.port
                invalid = (config_layers.url_has_userinfo(value) or parts.query or parts.fragment or "?" in value
                           or ";" in value or parts.scheme.lower() not in ("http", "https") or not parts.hostname
                           or (port is not None and not 1 <= port <= 65535))
            except ValueError:  # e.g. a fullwidth "＠" in the netloc, or a port out of range
                invalid = True
            if invalid:
                raise ValueError(PLEX_URL_INVALID_MESSAGE)
    for key in clear:
        _reject_if_not_editable(key)

    # Never seed the saved settings file from the .env.example template:
    # that copied host-side Compose values (DOWNLOADS_PATH=./downloads,
    # BEETS_CONFIG_PATH=./beets, ...) into the app's environment (BI-1).
    # The file holds only keys that were explicitly saved.

    desired = dict(updates)
    for key in clear:
        desired[key] = ""

    lines: List[str] = []
    seen = set()
    for entry in entries:
        if entry.get("type") == "var":
            key = str(entry.get("key") or "")
            if key in desired:
                lines.append(f"{key}={_format_env_value(desired[key])}")
                seen.add(key)
            else:
                lines.append(str(entry.get("raw") or ""))
        else:
            lines.append(str(entry.get("raw") or ""))
    missing = [key for key in desired if key not in seen]
    if missing:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append("# Added by setup")
        for key in missing:
            lines.append(f"{key}={_format_env_value(desired[key])}")

    _SETUP_ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
    backup_path = ""
    if exists:
        # Created 0600 via O_EXCL (it holds secrets); API callers get the
        # file name only, never the container path.
        backup = config_layers.create_private_file(
            _SETUP_ENV_FILE.with_name(f"{_SETUP_ENV_FILE.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}"),
            _SETUP_ENV_FILE.read_text(encoding="utf-8"),
            unique=True,
        )
        backup_path = backup.name
    config_layers.replace_private_file(_SETUP_ENV_FILE, "\n".join(lines).rstrip() + "\n")
    for key, value in desired.items():
        os.environ[key] = value
    try:
        import sys
        app_m = sys.modules.get("app")
        target_user_file = getattr(app_m, "_PERSISTED_BROWSER_USERNAME_FILE", _PERSISTED_BROWSER_USERNAME_FILE) if app_m else _PERSISTED_BROWSER_USERNAME_FILE
        persist_fn = getattr(app_m, "_persist_file_atomically", None) if app_m else None

        if persist_fn is None:
            def persist_fn(target_file: Path, content: str) -> bool:
                try:
                    store, relative_name = _config_store_for_target(target_file)
                    current = store.read_text_record(relative_name)
                    store.save_text(
                        relative_name,
                        content,
                        is_secret=True,
                        expected_revision=current.get("revision"),
                    )
                    return True
                except Exception:
                    return False

        if updates.get("BEETS_WEB_USERNAME"):
            persist_fn(target_user_file, updates["BEETS_WEB_USERNAME"])
        elif "BEETS_WEB_USERNAME" in clear:
            _remove_config_file(target_user_file)
    except Exception:
        pass
    return backup_path


def _check_path(path_value: str, *, require_writable: bool) -> Dict[str, Any]:
    result: Dict[str, Any] = {"path": path_value, "exists": False, "writable": False, "error": ""}
    if not path_value:
        result["error"] = "not configured"
        return result
    p = Path(path_value)
    try:
        if not p.exists():
            p.mkdir(parents=True, exist_ok=True)
        result["exists"] = p.is_dir() or p.is_file()
        if require_writable:
            probe = p / ".setup_write_test" if p.is_dir() else p
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            result["writable"] = True
        else:
            result["writable"] = os.access(str(p), os.W_OK)
    except Exception as ex:
        app.logger.warning("Path check failed for %r: %s", path_value, type(ex).__name__)
        result["error"] = "Could not verify this path."
    return result



_REDACTED = "[redacted]"

# Named key/value secrets: matches any identifier ending in one of the
# listed keywords (api_key/token/password/secret/auth), regardless of what
# prefix precedes it -- e.g. lidarr_api_key, slskd_api_key, plex_token,
# discogs_user_token, access_token, refresh_token, client_secret,
# user_token, auth_token all end in a covered keyword and are redacted by
# this single pattern without needing to enumerate every provider name.
#
# The negative lookahead after the separator keeps this idempotent:
# `_redact_diagnostic_text()` is applied repeatedly to the same text today
# (remote status normalization, failure-line extraction, and
# integration payload serialization each call it), so a value that is
# already exactly the `[redacted]` placeholder (optionally quoted, any
# case) must be left alone rather than re-matched -- otherwise the bare
# alternative's excluded-character class (which stops short of `]` so it
# doesn't swallow a trailing brace/bracket from surrounding structured
# text) partially re-matches the placeholder and strands its closing
# bracket, appending an extra `]` on every additional pass.
_SECRET_KV_RE = re.compile(
    r"""(?ix)
    # Start only where a name run starts, never inside one: "\b" let each
    # "a" of "a-a-a-..." start a scan to the end of the run, O(n^2) (#524).
    (?<![a-z0-9_-])
    # The name is shared with app_runtime (#654).
    (""" + SECRET_NAME_PATTERN + r""")
    (["']?\s*[:=]\s*)
    # Already redacted only when the placeholder ends the value: in
    # "[REDACTED],y" the ",y" is still part of the secret (#524).
    # The scheme words are shared with app_runtime (#660: "token=Negotiate x").
    (?!['"]?(?:""" + SECRET_SCHEME_PATTERN + r"""\s+)?\[redacted\]['"]?(?:\s|$))
    ((?:""" + SECRET_SCHEME_PATTERN + r"""\s+)?)
    # The value extent is shared with app_runtime (#524, #647).
    """ + SECRET_VALUE_PATTERN,
    re.VERBOSE | re.DOTALL,
)

# Exact secret variable names and their legacy aliases, which the generic
# pattern above may not match (QBIT_PASS, QB_PASS). A bare value runs to the
# next whitespace, and an unterminated quoted one to the end of the text: the
# whole value is known to be secret, so this over-redacts rather than leaks.
_SECRET_NAME_KV_RE = re.compile(
    r"""(?is)\b(%s)(["']?\s*[:=]\s*)(?!['"]?\[redacted\]['"]?)(?:"(?:[^"\\]|\\.)*"?|'(?:[^'\\]|\\.)*'?|\S+)"""
    % "|".join(sorted(
        re.escape(name)
        for name in (*config_layers.SECRET_KEYS, *config_layers.LEGACY_ENV_ALIASES)
        if config_layers.is_secret_name(name)
    ))
)

# Authorization / Proxy-Authorization headers, with or without a Bearer/Basic
# scheme prefix (the scheme itself is not secret and is kept for context).
# The value runs to the end of the line: another scheme, or a quoted value,
# may hold spaces (#524).
_AUTH_HEADER_RE = re.compile(r"(?i)\b(Authorization|Proxy-Authorization)(\s*:\s*)(?:(Bearer|Basic)(\s+))?[^\r\n]*")

# Cookie / Set-Cookie header values -- redact the entire header value through
# end-of-line (not just the first token) so multi-value headers like
# `Cookie: session=alpha; refresh=bravo` don't leave later cookie pairs
# exposed. `[^\r\n]*` stops at the line boundary so it never consumes a
# following diagnostic line, and replacing the whole match unconditionally
# with the header name/separator/marker makes this self-healing and
# idempotent regardless of what (if anything) an earlier redaction pass
# left behind in the header value.
_COOKIE_HEADER_RE = re.compile(r"(?im)\b(Set-Cookie|Cookie)(\s*:\s*)[^\r\n]*")

# Credentials embedded in a URL's userinfo, e.g. https://user:password@host/
# Anchored on "://" for any scheme: a "\b[a-z][a-z0-9+.-]*" scheme scan was
# O(n^2) on "a-a-a-..." (#524). The userinfo runs to the last "@" before a
# "/" or whitespace: a password may hold "@" (#654).
_URL_CREDENTIAL_RE = re.compile(r"(://)[^\s/]+@")

# Defense-in-depth cleanup: collapses a `[redacted]`/`[REDACTED]` marker
# followed by one or more stray `]` characters back down to a single clean
# marker. This mops up the specific corruption shape produced when *any*
# secret-shaped regex (including app.py's imported `_redact_security_text`,
# which this module does not control) re-scans text that already contains
# our placeholder: its bare-value character class also stops short of `]`,
# so it partially re-matches the placeholder and strands a trailing `]`
# rather than leaving it untouched. Applied as the last step of
# `_redact_diagnostic_text()` so the function is a safe fixed point after
# one pass no matter which upstream layer produced the placeholder.
_STRAY_REDACTED_BRACKET_RE = re.compile(r"(?i)(\[redacted\])\]+")


def _redact_diagnostic_text(text: str) -> str:
    """Redact secret-bearing diagnostic text before it can reach the System
    page. Covers named key/value secrets (quoted or bare, any prefix ending
    in api_key/token/password/pass/pwd/passphrase/secret/auth), Authorization/Proxy-Authorization
    headers (Bearer/Basic or bare), Cookie/Set-Cookie headers (the entire
    header value through end-of-line, not just the first cookie pair),
    query-string credentials, and credentials embedded in a URL's userinfo.

    This function may be called more than once on the same text as remote
    diagnostics are normalized and then serialized through integration
    payloads, so it must be idempotent: calling it again on its own output
    must return that output unchanged, with no accumulation of stray `]`
    characters and no corruption of an existing placeholder."""
    # Every pass here masks a whole value. The shorter generic patterns would
    # stop at a comma and hide the rest of the value from the later passes.
    redacted = _SECRET_NAME_KV_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{_REDACTED}", str(text or ""))
    redacted = _COOKIE_HEADER_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{_REDACTED}", redacted)
    redacted = _AUTH_HEADER_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}{m.group(3) or ''}{m.group(4) or ''}{_REDACTED}",
        redacted,
    )
    redacted = _SECRET_KV_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}{_REDACTED}", redacted)
    redacted = _URL_CREDENTIAL_RE.sub(lambda m: f"{m.group(1)}{_REDACTED}@", redacted)
    try:
        # Then app.py's generic secret-assignment/control-char sanitizer
        # (added for CodeQL exception sanitization), when the real app module
        # is importable. It runs last: it stops a value at a space or comma,
        # and run first it left the rest of the value behind its placeholder
        # (#524). routes_setup is also exercised in tests against a bare stub
        # `app` module (see test_routes_setup.py), so this must degrade
        # gracefully rather than raise.
        from app import _redact_security_text
        redacted = _redact_security_text(redacted)
    except Exception:
        pass
    redacted = _STRAY_REDACTED_BRACKET_RE.sub(lambda m: m.group(1), redacted)
    return redacted


def _redact_plugins_report(plugins_report: Dict[str, Any]) -> Dict[str, Any]:
    """`verify_all_plugins()` surfaces raw plugin-loader exception text (e.g.
    `summary.errors` and per-plugin `errors`/`note`) that can contain the same
    secret-bearing substrings `_redact_diagnostic_text()` scrubs elsewhere.
    This report is embedded verbatim under the top-level `"plugins"` key of
    `/api/setup/status`, a separate path from `diagnostics["plugin_failures"]`,
    so it needs its own redaction pass before being returned to the browser."""
    report = copy.deepcopy(plugins_report or {})
    summary = report.get("summary")
    if isinstance(summary, dict) and isinstance(summary.get("errors"), list):
        summary["errors"] = [_redact_diagnostic_text(str(line)) for line in summary["errors"]]
    categories = report.get("categories")
    plugin_lists = [report.get("plugins"), *(categories.values() if isinstance(categories, dict) else [])]
    for plugins in plugin_lists:
        if not isinstance(plugins, list):
            continue
        for plugin in plugins:
            if not isinstance(plugin, dict):
                continue
            for field in ("errors", "note"):
                value = plugin.get(field)
                if isinstance(value, list):
                    plugin[field] = [_redact_diagnostic_text(str(line)) for line in value]
                elif isinstance(value, str):
                    plugin[field] = _redact_diagnostic_text(value)
    return report


def _remote_failure_shape(
    error: str,
    *,
    timed_out: bool = False,
    diagnostic_error: str = "",
    remote_error: str = "unavailable",
) -> Dict[str, Any]:
    safe_error = _redact_diagnostic_text(error or "Beets inside Web Manager is unavailable.")
    return {
        "available": False,
        "path": BEETS_LOCATION,
        "version": "",
        "diagnostic_error": _redact_diagnostic_text(diagnostic_error),
        "plugin_loader_ok": False,
        "plugin_loader_timed_out": bool(timed_out),
        "plugin_loader_error": safe_error,
        "configured_plugins": [],
        "loaded_plugins": [],
        "installed_plugins": {},
        "pluginpath": [],
        "plugin_failures": [],
        "replaygain_backend": "",
        "replaygain_command": "",
        "discogs_token_configured": bool(config_layers.legacy_env_value("DISCOGS_TOKEN")),
        "listenbrainz_token_configured": bool(os.environ.get("LISTENBRAINZ_TOKEN")),
        "fpcalc_available": False,
        "fpcalc_path": "",
        "ffmpeg_available": False,
        "ffmpeg_path": "",
        "pyacoustid_available": False,
        "capabilities": {},
        "remote_reachable": False,
        "remote_error": remote_error,
        "paths": {},
        "engine_compatibility": {
            "compatible": False,
            "installed": False,
            "state": remote_error,
            "plugin_version": "",
            "protocol_version": "",
            "expected_protocol_version": _EXPECTED_PROTOCOL_VERSION,
            "message": diagnostic_error,
        },
    }


def _local_path_report(path: Path, *, require_writable: bool = False) -> Dict[str, Any]:
    """Report a Web Manager-local mounted path's real state.

    Replaces the legacy control-agent path-report shape, which described
    paths as seen by the (now-deleted) remote control agent. Web Manager
    now owns /config and /downloads directly, so these are real local
    filesystem checks, not a remote proxy."""
    try:
        exists = path.exists()
        is_dir = path.is_dir() if exists else False
        readable = exists and os.access(path, os.R_OK)
        writable = exists and os.access(path, os.W_OK)
    except Exception:
        exists = is_dir = readable = writable = False
    ok = exists and is_dir and readable and (writable if require_writable else True)
    return {
        "path": str(path),
        "exists": exists,
        "is_dir": is_dir,
        "readable": readable,
        "writable": writable,
        "ok": ok,
    }


def _local_file_report(path: Path, *, require_writable: bool = False) -> Dict[str, Any]:
    """File variant of _local_path_report (BI-15): a config FILE is ok when
    it exists, is a regular file and is readable -- never "is_dir"."""
    try:
        exists = path.exists()
        is_file = path.is_file() if exists else False
        readable = exists and os.access(path, os.R_OK)
        writable = exists and os.access(path, os.W_OK)
    except Exception:
        exists = is_file = readable = writable = False
    ok = exists and is_file and readable and (writable if require_writable else True)
    return {
        "path": str(path),
        "exists": exists,
        "is_dir": False,
        "is_file": is_file,
        "readable": readable,
        "writable": writable,
        "ok": ok,
    }


def _web_manager_downloads_root() -> Path:
    """Downloads/staging mount inside THIS container: DOWNLOADS_ROOT (default
    /downloads). Never DOWNLOADS_PATH -- that is the host-side Compose
    bind-mount source and means nothing in here (BI-3)."""
    return Path(config_layers.downloads_root())


def _checked_beets_config_path() -> Tuple[Path, str]:
    """BEETS_CONFIG through the same BEETSDIR containment check that
    provisioning and the config editors use (#222 QA F2), so status and
    provisioning agree. On refusal: the raw path (for local mount checks
    only) and a fixed user-facing message; otherwise an empty message.
    The message is a constant, never str(exc) (SEC-237-1)."""
    from backend.config_manager import CONFIG_PATH_ERROR_MESSAGE, ConfigPathError, get_config_path
    try:
        return get_config_path(), ""
    except ConfigPathError:
        return Path(config_layers.beets_config_file()), CONFIG_PATH_ERROR_MESSAGE


def _local_paths_report(config_path: Path) -> Dict[str, Any]:
    """Web Manager's own mounts, checked locally. Independent of whether
    Beets started (BI-7)."""
    music = _local_path_report(_web_manager_music_root())
    music["path"] = config_layers.music_root()
    downloads = _local_path_report(_web_manager_downloads_root(), require_writable=True)
    downloads["path"] = config_layers.downloads_root()
    return {
        "config": _local_path_report(config_path.parent, require_writable=True),
        "music_library": music,
        "downloads": downloads,
        "beets_config": _local_file_report(config_path),
    }


def _web_manager_music_root() -> Path:
    """Where the Beets library is mounted inside THIS (Web Manager) container.

    Same rule as backend.app_runtime.MUSIC_ROOT (env MUSIC_ROOT, default
    /music, the path every shipped compose file mounts), read at call time
    so the setup check never carries its own hard-coded library path
    (#143). It is a Web Manager-local check: Web Manager reads library
    files itself (duplicate scan, fingerprints, artwork), so its own mount
    is what has to be readable. Beets' own `directory` is compared with it
    by the engine self-test (`library_dir_mismatch`)."""
    return Path(config_layers.music_root())


def _parse_replaygain_settings(config_text: str) -> Tuple[str, str]:
    """Best-effort local parse of config.yaml's replaygain: backend/command.

    Web Manager does not probe the replaygain backend binaries
    (ffmpeg/bs1770gain/etc.), so this reports what's *configured*, not
    whether the backend binary is actually present there."""
    backend = ""
    command = ""
    m = re.search(r"^replaygain:\s*$", config_text, re.MULTILINE)
    if not m:
        return backend, command
    block = config_text[m.end():]
    backend_m = re.search(r"^\s+backend:\s*(\S+)", block, re.MULTILINE)
    if backend_m:
        backend = backend_m.group(1).strip().strip("'\"")
    command_m = re.search(r"^\s+command:\s*(\S+)", block, re.MULTILINE)
    if command_m:
        command = command_m.group(1).strip().strip("'\"")
    return backend, command


def _beets_plugin_diagnostics(config_path: Path) -> Dict[str, Any]:
    """Return Beets plugin diagnostics from Beets (via BeetsAdapter),
    never from a local `beet` executable or the deleted control agent.

    The returned shape preserves the public setup-status fields the
    frontend already consumes, but every value now comes from either the
    webmanager integration plugin's live handshake or a real local
    filesystem check of Web Manager's own /config and /downloads mounts.
    Any connection or handshake failure fails closed: plugin_loader_ok is
    false and no configured/loaded plugin is trusted.
    """
    from backend.beets_adapter import beets_adapter, BeetsAdapterAuthError, BeetsAdapterTimeoutError

    def _remote_beets_diagnostics_failure(*args, **kwargs) -> Dict[str, Any]:
        failure = _remote_failure_shape(*args, **kwargs)
        # Local mounts are still checked for real; fpcalc is reported by the
        # webmanager plugin, so while Beets is not running it is "unknown",
        # not "missing" (BI-7).
        failure["paths"] = _local_paths_report(config_path)
        failure["fpcalc_state"] = "unknown"
        return failure

    try:
        plugin_status = beets_adapter.get_plugin_status()
    except BeetsAdapterAuthError:
        return _remote_beets_diagnostics_failure(
            "Beets' webmanager plugin authentication failed.",
            diagnostic_error="Beets' webmanager plugin authentication failed.",
            remote_error="authentication_failed",
        )
    except BeetsAdapterTimeoutError:
        return _remote_beets_diagnostics_failure(
            "Beets' webmanager plugin status request timed out.",
            timed_out=True,
            diagnostic_error="Beets' webmanager plugin status request timed out.",
            remote_error="timeout",
        )
    except Exception:
        return _remote_beets_diagnostics_failure(
            "Beets inside Web Manager is unavailable.",
            diagnostic_error="Beets inside Web Manager is unavailable.",
            remote_error="unavailable",
        )

    if not isinstance(plugin_status, dict) or not plugin_status.get("protocol_version"):
        return _remote_beets_diagnostics_failure(
            "Malformed webmanager plugin status response.",
            diagnostic_error="Malformed webmanager plugin status response.",
            remote_error="malformed_response",
        )

    try:
        stats = beets_adapter.get_stats()
        beets_version = str(plugin_status.get("beets_version") or "")
    except Exception:
        stats = {}
        beets_version = str(plugin_status.get("beets_version") or "")

    loaded_plugins = list(dict.fromkeys(str(p) for p in (plugin_status.get("loaded_plugins") or []) if str(p).strip()))

    # SEC-237-3: never read, or put on sys.path, a config path that
    # get_config_path() refuses (outside BEETSDIR, symlinked out, relative).
    checked_path, path_refused = _checked_beets_config_path()
    config_path_usable = not path_refused and Path(config_path) == checked_path
    try:
        if not config_path_usable:
            raise RuntimeError("Beets config path refused; plugin verification skipped")
        from backend.beets_plugins import verify_all_plugins
        plugins_report = verify_all_plugins(
            config_path.parent, config_file=config_path, loaded_plugins=loaded_plugins
        )
        configured_plugins = sorted({
            p["name"] for p in plugins_report.get("plugins", []) if p.get("enabled")
        })
        plugin_failures = plugins_report.get("summary", {}).get("errors", [])
        mb_entry = next((p for p in plugins_report.get("plugins", []) if p.get("name") == "musicbrainz"), {})
        musicbrainz_cause = mb_entry.get("cause")
        musicbrainz_note = "" if mb_entry.get("healthy") else str(mb_entry.get("note") or "")
        # A missing musicbrainz is its own, plainer problem (setup status
        # blocking reason + MusicBrainz integration state), not a loader failure.
        unhealthy_required = {
            p.get("name") for p in (plugins_report.get("categories") or {}).get("required", [])
            if not p.get("healthy")
        }
        plugin_loader_ok = (bool(plugins_report.get("all_required_healthy", True))
                            or unhealthy_required == {"musicbrainz"})
    except Exception as ex:
        # Security F6: the type only; str(ex) can carry config text or paths.
        app.logger.warning("Plugin verification failed in diagnostics: %s", type(ex).__name__)
        configured_plugins = []
        plugin_failures = []
        # #892 QA N-c: unverified means unknown, never healthy.
        plugin_loader_ok = False
        verification_failed = True
        musicbrainz_cause = None
        musicbrainz_note = ""
    else:
        verification_failed = False

    loader_error = ""
    if verification_failed:
        loader_error = "Beets plugins could not be verified, so their state is unknown. See the log."
    elif not plugin_loader_ok and plugin_failures:
        loader_error = "; ".join(plugin_failures[:3])
    elif not plugin_loader_ok:
        loader_error = "One or more required Beets plugins are not healthy."

    config_text = ""
    try:
        if config_path_usable and config_path.exists():
            config_text = config_path.read_text(encoding="utf-8")
    except Exception:
        pass
    replaygain_backend, replaygain_command = _parse_replaygain_settings(config_text)

    capabilities = set(plugin_status.get("capabilities") or [])
    # mbsubmit capability implies the chroma plugin (and therefore
    # pyacoustid/fpcalc) is available inside the stock Beets container --
    # Web Manager has no local binary of its own to check.
    mbsubmit_available = "mbsubmit" in capabilities

    # Fingerprinting needs the chroma plugin loaded (#143: no chroma ->
    # blocking, unchanged). Plugin >= 1.6.0 additionally probes fpcalc on
    # PATH inside the Beets container (BI-14), so a loaded chroma with no
    # binary is now also reported as missing. Older plugins cannot probe,
    # so for them the capability inference alone decides, as before.
    binaries_reported = "fpcalc_available" in plugin_status
    fpcalc_available = mbsubmit_available
    if binaries_reported:
        fpcalc_available = mbsubmit_available and bool(plugin_status.get("fpcalc_available"))
    fpcalc_state = "available" if fpcalc_available else "missing"
    if "ffmpeg_available" in plugin_status:
        ffmpeg_available: Any = bool(plugin_status.get("ffmpeg_available"))
    else:
        ffmpeg_available = bool(replaygain_backend == "ffmpeg")

    return {
        "available": True,
        "path": BEETS_LOCATION,
        "version": beets_version,
        "diagnostic_error": "",
        "plugin_loader_ok": plugin_loader_ok,
        "plugin_loader_timed_out": False,
        "plugin_loader_error": _redact_diagnostic_text(loader_error),
        "plugin_verification_failed": verification_failed,
        "diagnostics_fresh": True,
        "diagnostics_cache_age_seconds": 0,
        "diagnostics_refresh_error": "",
        "configured_plugins": configured_plugins,
        "loaded_plugins": loaded_plugins,
        "musicbrainz_cause": musicbrainz_cause,
        "musicbrainz_note": musicbrainz_note,
        "installed_plugins": {},
        "pluginpath": ["/config/beetsplug"],
        "plugin_failures": [_redact_diagnostic_text(str(line)) for line in (plugin_failures or [])][:12],
        "replaygain_backend": replaygain_backend,
        "replaygain_command": replaygain_command,
        "discogs_token_configured": bool(config_layers.legacy_env_value("DISCOGS_TOKEN")),
        "listenbrainz_token_configured": bool(os.environ.get("LISTENBRAINZ_TOKEN")),
        "fpcalc_available": fpcalc_available,
        # Plugin >= 1.30.0 reports which fpcalc it found; older plugins omit it.
        "fpcalc_path": str(plugin_status.get("fpcalc_path") or "") if fpcalc_available else "",
        "ffmpeg_available": ffmpeg_available,
        "ffmpeg_path": "",
        "pyacoustid_available": mbsubmit_available,
        "binaries_reported_by_plugin": binaries_reported,
        "beets_library": _plugin_library_report(plugin_status),
        "capabilities": {
            "acoustid_lookup": {
                "fpcalc_available": fpcalc_available,
                "chroma_loaded": mbsubmit_available,
                "pyacoustid_available": mbsubmit_available,
            },
        },
        "remote_reachable": True,
        "remote_error": "",
        "paths": _local_paths_report(config_path),
        "fpcalc_state": fpcalc_state,
        "engine_compatibility": _check_integration_plugin_compatibility(plugin_status),
    }


_EXPECTED_PROTOCOL_VERSION = "1.0"

_UNKNOWN = "unknown"


def _plugin_library_report(plugin_status: Dict[str, Any]) -> Dict[str, Any]:
    """Beets' own view of its library and roots, as reported by the
    webmanager plugin (>= 1.6.0). Beets stays authoritative: Web Manager
    reports and compares these, never rewrites them. Fields an older
    plugin does not send are the string "unknown"."""

    def _field(name: str) -> Any:
        if name not in plugin_status:
            return _UNKNOWN
        return plugin_status.get(name)

    return {
        "library_directory": _field("library_directory"),
        "library_path": _field("library_path"),
        "allowed_roots": _field("allowed_roots"),
        "import_roots": _field("import_roots"),
        "web_include_paths": _field("web_include_paths"),
    }


def _bundled_plugin_version() -> str:
    """Version of the webmanager plugin shipped in THIS Web Manager image
    (what provisioning copies into /config/beetsplug).

    Loaded by file path: importing ``beetsplug.webmanager.version`` would run
    the package ``__init__``, which needs ``beets`` -- not installed in the
    Web Manager image."""
    try:
        from backend.beets_plugins import SOURCE_BEETSPLUG_DIR
        spec = importlib.util.spec_from_file_location(
            "_bwm_bundled_webmanager_version",
            SOURCE_BEETSPLUG_DIR / "webmanager" / "version.py",
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return str(module.PLUGIN_VERSION)
    except Exception:
        return ""


def _check_integration_plugin_compatibility(plugin_status: Dict[str, Any]) -> Dict[str, Any]:
    """Compare the running webmanager integration plugin's handshake against
    what this Web Manager version expects. Replaces the legacy control-agent
    "engine_release"/"control_api_version" compatibility concept -- the
    only thing that can now be incompatible is the integration PLUGIN
    protocol, never a separate "engine" release."""
    protocol_version = str(plugin_status.get("protocol_version") or "").strip()
    plugin_version = str(plugin_status.get("plugin_version") or "").strip()

    installed = bool(protocol_version)
    compatible = installed and protocol_version == _EXPECTED_PROTOCOL_VERSION
    message = ""
    if not installed:
        state = "not_installed"
        message = "The webmanager plugin did not answer inside Web Manager."
    elif not compatible:
        state = "incompatible"
        message = (
            f"Integration plugin protocol version ({protocol_version}) does not match "
            f"the version Web Manager expects ({_EXPECTED_PROTOCOL_VERSION}). "
            "Use the published Web Manager image."
        )
    else:
        state = "compatible"

    # BI-4: same protocol, but Beets is still running an older/newer copy of
    # the plugin than the one this image provisioned (provisioning updates
    # /config/beetsplug, Beets only loads plugins at start-up). Still
    # compatible -- never blocking -- but the new diagnostics fields stay
    # "unknown" until stock Beets is restarted.
    bundled_version = _bundled_plugin_version()
    restart_required = bool(
        compatible and bundled_version and plugin_version and plugin_version != bundled_version
    )
    if restart_required:
        state = "restart_required"
        message = (
            f"Beets is running webmanager plugin {plugin_version}, but this image ships "
            f"{bundled_version}. Restart Web Manager."
        )

    return {
        "compatible": compatible,
        "installed": installed,
        "state": state,
        "plugin_version": plugin_version,
        "bundled_plugin_version": bundled_version,
        "restart_required": restart_required,
        "protocol_version": protocol_version,
        "expected_protocol_version": _EXPECTED_PROTOCOL_VERSION,
        "message": message,
    }

def _plugin_failure_for(failures: List[str], plugin: str) -> str:
    plugin_l = plugin.lower()
    for failure in failures:
        lower = failure.lower()
        if plugin_l in lower or (plugin_l == "replaygain" and "replaygain" in lower):
            return failure
    return ""


PLEX_URL_INVALID_MESSAGE = (
    "PLEX_URL must be a plain http:// or https:// address such as http://192.168.1.20:32400, without a "
    "user name, password, query string (?X-Plex-Token=...) or fragment. Put the token in PLEX_TOKEN."
)


def _plex_integration_configured() -> bool:
    """Plex is configured exactly when the Plex workflows can use it: a URL
    and a token from the environment or the Beets config.yaml plex: stanza."""
    from backend.plex_service import _plex_configured
    return _plex_configured()


def _integration_status(
    *,
    configured: bool,
    required: bool = False,
    state: str | None = None,
    note: str = "",
    detail: str = "",
) -> Dict[str, Any]:
    resolved_state = state or ("configured" if configured else "not_configured")
    payload: Dict[str, Any] = {
        "configured": bool(configured),
        "required": bool(required),
        "state": resolved_state,
    }
    if note:
        # Defense-in-depth: note/detail text can originate from sanitized
        # diagnostic output built elsewhere in this module, but redacting
        # again here means no integration payload can leak a secret even if
        # a future caller forgets to sanitize before passing it in.
        payload["note"] = _redact_diagnostic_text(note)
    if detail:
        payload["detail"] = _redact_diagnostic_text(detail)
    return payload


_MUSICBRAINZ_NOT_LOADED = (
    "The musicbrainz plugin is not loaded, so imports cannot find matches. Make sure `musicbrainz` "
    "is in `plugins:` and not in `disabled_plugins:` in config.yaml (Settings › config.yaml, or "
    "System → Enable MusicBrainz when musicbrainz is simply not listed; the musicbrainz plugin note "
    "says which), then restart Web Manager (Restart app in the top-right menu, or restart the container)"
)


def _musicbrainz_setup_warning(cause: Any, note: Any) -> str:
    """POST /api/setup/complete's warning when setup completes without
    musicbrainz (QA N5). The System button is named only for `not_listed`, the
    one cause it fixes; otherwise the plugin's own note says what to change
    (#892 QA F2)."""
    head = ("Setup is complete, but MusicBrainz isn't loaded: matching and import won't find "
            "candidates until it is fixed. ")
    if cause == "not_listed":
        return head + ("Go to System and use Enable MusicBrainz (or add `musicbrainz` to `plugins:` in "
                       "Settings › config.yaml), then restart Web Manager (Restart app in the top-right "
                       "menu, or restart the container).")
    note = str(note or "").strip() or _MUSICBRAINZ_NOT_LOADED + "."
    if cause == "listed_not_loaded":
        return head + note  # a restart is the fix, not a config.yaml edit
    return head + "In Settings › config.yaml: " + note


def _musicbrainz_integration_status(diagnostics: Dict[str, Any]) -> Dict[str, Any]:
    """MusicBrainz is Beets' core metadata source and a required service.

    Since Beets 2.4 it is the `musicbrainz` plugin: when Beets did not load
    it, Beets has no metadata source and every import finds no candidate, so
    this reports "installed_but_disabled" rather than "connected" (WB-01
    Q1b-D02). Otherwise it reports engine/plugin-loader health, and it never
    depends on any AI provider credential.
    """
    if not diagnostics.get("remote_reachable"):
        return _integration_status(
            configured=False, required=True, state="unavailable",
            note="Beets control agent is unreachable; MusicBrainz status cannot be confirmed.",
        )
    if not diagnostics.get("plugin_loader_ok"):
        return _loader_failed_status(diagnostics, required=True)
    if "musicbrainz" not in (diagnostics.get("loaded_plugins") or []):
        # The plugin report's machine-readable cause (beets_plugins.musicbrainz_cause)
        # and its cause-specific note; the generic text only when there is none.
        return {**_integration_status(
            configured=False, required=True, state="installed_but_disabled",
            note=diagnostics.get("musicbrainz_note") or _MUSICBRAINZ_NOT_LOADED,
        ), "cause": diagnostics.get("musicbrainz_cause")}
    return {**_integration_status(
        configured=True, required=True, state="connected",
        note="Core Beets metadata source; always available, no user API key required.",
    ), "cause": None}


# Integration keys that represent an external/network service (MusicBrainz,
# AcoustID, AI, Plex, ...) as opposed to a togglable Beets plugin
# (fetchart, embedart, scrub, mbsync, ...). Used only to tag each entry's
# "category" in the setup-status response so the frontend can render
# "External Services" and "Beets Capabilities / Plugins" as visually
# distinct groups instead of one flat, undifferentiated list -- see
# docs/CONFIGURATION.md's "MusicBrainz is not a plugin" note.
_SERVICE_INTEGRATION_KEYS = {"musicbrainz", "acoustid", "ai", "plex", "lidarr", "slskd"}


def _plugin_integration_status(
    name: str,
    diagnostics: Dict[str, Any],
    *,
    required: bool = False,
    configured_when_enabled: bool = True,
    token_configured: bool | None = None,
    note: str = "",
) -> Dict[str, Any]:
    configured_plugins = set(diagnostics.get("configured_plugins") or [])
    loaded_plugins = set(diagnostics.get("loaded_plugins") or [])
    failures = list(diagnostics.get("plugin_failures") or [])
    failure = _plugin_failure_for(failures, name)
    if failure:
        return _integration_status(
            configured=False,
            required=required,
            state="dependency_plugin_missing",
            detail=failure,
        )
    if not diagnostics.get("plugin_loader_ok"):
        # The loader itself did not complete successfully (nonzero exit,
        # timeout, missing config, missing executable) for a reason other
        # than this specific plugin -- do not report this plugin as
        # configured/healthy just because its name appears in config.yaml;
        # `configured_plugins` is already empty in this case (see
        # _beets_plugin_diagnostics), but this explicit check keeps the
        # invariant true even if that ever changes.
        return _integration_status(
            configured=False,
            required=required,
            state="plugin_loader_failed",
            detail=str(diagnostics.get("plugin_loader_error") or ""),
            note=_loader_failed_note(diagnostics),
        )
    if name not in configured_plugins:
        return _integration_status(
            configured=False,
            required=required,
            state="installed_but_disabled",
            note="Plugin is installed but not enabled in config.yaml.",
        )
    if name not in loaded_plugins:
        return _integration_status(
            configured=False,
            required=required,
            state="dependency_plugin_missing",
            note="Plugin is enabled in config.yaml but was not loaded by the Beets engine.",
        )
    if token_configured is not None:
        return _integration_status(
            configured=bool(token_configured),
            required=required,
            state="configured" if token_configured else "not_configured",
            note=note,
        )
    return _integration_status(
        configured=configured_when_enabled,
        required=required,
        state="configured" if configured_when_enabled else "not_configured",
        note=note,
    )


def _loader_failed_status(diagnostics: Dict[str, Any], *, required: bool = False) -> Dict[str, Any]:
    """Shared fallback for integrations that depend on the plugin loader
    having actually run successfully (used when there's no single named
    plugin to blame via _plugin_failure_for)."""
    return _integration_status(
        configured=False,
        required=required,
        state="plugin_loader_failed",
        detail=str(diagnostics.get("plugin_loader_error") or ""),
        note=_loader_failed_note(diagnostics),
    )


_PLUGIN_VERIFICATION_NOT_RUN = "Beets plugin verification could not run, so plugin state is unknown — see the log."


def _loader_failed_note(diagnostics: Dict[str, Any]) -> str:
    """#892 QA N-3: say plainly when verification itself could not run."""
    if diagnostics.get("plugin_verification_failed"):
        return "Beets plugin verification could not run, so plugin state is unknown. See the log."
    return "Beets plugin loader did not complete successfully; plugin state cannot be confirmed."


def _acoustid_integration_status(diagnostics: Dict[str, Any], fpcalc_available: bool) -> Dict[str, Any]:
    plugin_failures = list(diagnostics.get("plugin_failures") or [])
    chroma_failure = _plugin_failure_for(plugin_failures, "chroma")
    if chroma_failure:
        return _integration_status(
            configured=False,
            state="dependency_plugin_missing",
            detail=chroma_failure,
            note="Chroma plugin failed to load.",
        )
    if not diagnostics.get("plugin_loader_ok"):
        return _loader_failed_status(diagnostics)
    if not fpcalc_available:
        return _integration_status(
            configured=False,
            state="dependency_plugin_missing",
            note="fpcalc is missing.",
        )
    configured_plugins = set(diagnostics.get("configured_plugins") or [])
    loaded_plugins = set(diagnostics.get("loaded_plugins") or [])
    if "chroma" not in configured_plugins:
        return _integration_status(
            configured=False,
            state="installed_but_disabled",
            note="Chroma plugin is installed but not enabled in config.yaml.",
        )
    if "chroma" not in loaded_plugins:
        return _integration_status(
            configured=False,
            state="dependency_plugin_missing",
            note="Chroma is enabled but was not loaded by the Beets engine.",
        )
    if not diagnostics.get("pyacoustid_available"):
        return _integration_status(
            configured=False,
            state="dependency_plugin_missing",
            note="pyacoustid is missing in the Beets engine.",
        )
    from helpers_mb import acoustid_api_key
    if not acoustid_api_key():
        # IA-12: no built-in fallback key -- lookups need the operator's key.
        return _integration_status(
            configured=False,
            state="not_configured",
            note="AcoustID not configured: set ACOUSTID_API_KEY (an application key from acoustid.org/new-application).",
        )
    return _integration_status(
        configured=True,
        state="configured",
        note="Fingerprinting and AcoustID lookup support are available; submission also requires a user key.",
    )


def _replaygain_integration_status(diagnostics: Dict[str, Any], ffmpeg_path: str | None) -> Dict[str, Any]:
    plugin_failures = list(diagnostics.get("plugin_failures") or [])
    replaygain_failure = _plugin_failure_for(plugin_failures, "replaygain")
    if replaygain_failure:
        return _integration_status(
            configured=False,
            state="dependency_plugin_missing",
            detail=replaygain_failure,
            note="ReplayGain plugin failed to load.",
        )
    if not diagnostics.get("plugin_loader_ok"):
        return _loader_failed_status(diagnostics)
    configured_plugins = set(diagnostics.get("configured_plugins") or [])
    loaded_plugins = set(diagnostics.get("loaded_plugins") or [])
    replaygain_backend = diagnostics.get("replaygain_backend") or ""
    replaygain_command = diagnostics.get("replaygain_command") or ""
    if "replaygain" not in configured_plugins:
        return _integration_status(
            configured=False,
            state="installed_but_disabled",
            note="ReplayGain must use an installed backend.",
        )
    if "replaygain" not in loaded_plugins:
        return _integration_status(
            configured=False,
            state="dependency_plugin_missing",
            note="ReplayGain is enabled but was not loaded by the Beets engine.",
        )
    # Consume remote engine capability if available
    capabilities = diagnostics.get("capabilities")
    rg_cap = capabilities.get("replaygain") if isinstance(capabilities, dict) else None

    if isinstance(rg_cap, dict) and rg_cap.get("available"):
        note_text = "ReplayGain is loaded and available."
        if replaygain_backend == "command":
            cmd_info = f" ({replaygain_command})" if replaygain_command else ""
            note_text = f"ReplayGain uses command backend{cmd_info}."
        elif replaygain_backend == "ffmpeg":
            note_text = "ReplayGain uses the installed ffmpeg backend."
        elif replaygain_backend:
            note_text = f"ReplayGain uses the {replaygain_backend} backend."

        return _integration_status(
            configured=True,
            state="configured",
            note=note_text,
        )

    if replaygain_backend == "ffmpeg" and (ffmpeg_path or diagnostics.get("ffmpeg_available")) and not replaygain_command:
        return _integration_status(
            configured=True,
            state="configured",
            note="ReplayGain uses the installed ffmpeg backend.",
        )

    if replaygain_backend == "command" or replaygain_command:
        return _integration_status(
            configured=True,
            state="configured",
            note=f"ReplayGain uses command backend ({replaygain_command or 'configured'}).",
        )

    return _integration_status(
        configured=False,
        state="dependency_plugin_missing",
        note="ReplayGain must use an installed backend.",
    )


def _fetchart_namespace_probe() -> Dict[str, bool]:
    """In-process check that beetsplug.fetchart actually resolves from the
    installed Beets distribution, and that beetsplug's own __path__ shows a
    real merge of more than one directory (bundled + installed) rather than
    one directory exclusively shadowing the other -- the exact failure a
    beetsplug/__init__.py package initializer previously caused. Never
    raises; a broken import here is itself the signal.

    Deliberately avoids matching the literal string "site-packages" in a
    resolved module's path -- that string is specific to one installation
    layout and is absent for editable installs, some distro dist-packages
    layouts, and other valid installed-package locations. Instead this
    checks that the resolved module does not live under this app's own
    bundled code directory, and cross-checks with importlib.metadata that
    beets itself is a real installed distribution.
    """
    importable_in_process = False
    installed = False
    bundled_namespace_merged = False
    app_root = str(Path(__file__).resolve().parent)

    def _is_bundled(path_str: str) -> bool:
        resolved = str(Path(path_str).resolve())
        return resolved == app_root or resolved.startswith(app_root + os.sep)

    try:
        spec = importlib.util.find_spec("beetsplug.fetchart")
        importable_in_process = spec is not None
        origin_is_bundled = bool(spec and spec.origin) and _is_bundled(spec.origin)
        try:
            import importlib.metadata as _metadata
            _metadata.distribution("beets")
            beets_distribution_installed = True
        except Exception:
            beets_distribution_installed = False
        installed = importable_in_process and beets_distribution_installed and not origin_is_bundled
        beetsplug_spec = importlib.util.find_spec("beetsplug")
        path_entries = [str(p) for p in list(getattr(beetsplug_spec, "submodule_search_locations", None) or [])]
        bundled_namespace_merged = (
            len(path_entries) > 1 and any(not _is_bundled(p) for p in path_entries)
        )
    except Exception:
        pass
    return {
        "importable_in_process": importable_in_process,
        "installed": installed,
        "bundled_namespace_merged": bundled_namespace_merged,
    }


def _fetchart_integration_status(diagnostics: Dict[str, Any]) -> Dict[str, Any]:
    """FetchArt diagnostic distinguishing configured/installed/importable/
    loadable-by-the-real-loader/namespace-merged/operational -- never
    reports operational merely because "fetchart" appears in config.yaml,
    find_spec() resolves something, or the dependency package is installed.
    Operational requires the authoritative Beets control-agent status to have
    loaded it, with no recognized plugin-failure pattern, in addition to
    every other signal.
    """
    plugin_failures = list(diagnostics.get("plugin_failures") or [])
    fetchart_failure = _plugin_failure_for(plugin_failures, "fetchart")
    configured_plugins = set(diagnostics.get("configured_plugins") or [])
    loaded_plugins = set(diagnostics.get("loaded_plugins") or [])
    configured = "fetchart" in configured_plugins
    loaded = "fetchart" in loaded_plugins
    probe = _fetchart_namespace_probe()
    loadable_by_beet_cli = bool(diagnostics.get("plugin_loader_ok")) and loaded and not fetchart_failure
    operational = bool(configured and loadable_by_beet_cli)

    if fetchart_failure:
        base = _integration_status(
            configured=False, required=True, state="dependency_plugin_missing",
            detail=fetchart_failure, note="FetchArt plugin failed to load.",
        )
    elif not diagnostics.get("plugin_loader_ok"):
        base = _loader_failed_status(diagnostics, required=True)
    elif not configured:
        base = _integration_status(
            configured=False, required=True, state="installed_but_disabled",
            note="FetchArt is installed but not enabled in config.yaml.",
        )
    elif not loaded:
        base = _integration_status(
            configured=False, required=True, state="dependency_plugin_missing",
            note="FetchArt is enabled but was not loaded by the Beets engine.",
        )
    else:
        base = _integration_status(
            configured=True, required=True, state="configured",
            note="Album artwork fetch is loaded and operational." if operational
            else "FetchArt is enabled but not confirmed operational.",
        )
    return {
        **base,
        "installed": probe["installed"],
        "importable_in_process": probe["importable_in_process"],
        "loadable_by_beet_cli": loadable_by_beet_cli,
        "bundled_namespace_merged": probe["bundled_namespace_merged"],
        "operational": operational,
    }


_STATUS_CACHE_LOCK = threading.Lock()
_STATUS_CACHE_DATA: Dict[str, Any] | None = None
_STATUS_CACHE_TS: float = 0.0
_STATUS_CACHE_TTL_SECONDS: float = 10.0
# How long a previously-good snapshot may still be served (marked "stale")
# after a rebuild attempt fails, e.g. the control agent goes down mid-outage.
# Bounded so a dead engine can never make /api/setup/status report old
# "healthy" data forever -- past this window a failed rebuild is a hard 503.
_STATUS_CACHE_MAX_STALE_SECONDS: float = 60.0


def _invalidate_setup_status_cache() -> None:
    """Drop the cached /api/setup/status snapshot so the next request rebuilds
    it from the live control agent instead of serving a now-outdated one.
    Call after any change that can affect setup status (env/config writes,
    auth token regeneration, setup completion)."""
    global _STATUS_CACHE_DATA, _STATUS_CACHE_TS
    with _STATUS_CACHE_LOCK:
        _STATUS_CACHE_DATA = None
        _STATUS_CACHE_TS = 0.0


def _norm_container_path(value: str) -> str:
    """Normalise a POSIX container path for comparison (no filesystem access)."""
    value = str(value or "").strip().replace("\\", "/")
    if not value:
        return ""
    return posixpath.normpath(value)


def _path_is_within(child: str, parent: str) -> bool:
    child_n = _norm_container_path(child)
    parent_n = _norm_container_path(parent)
    if not child_n or not parent_n:
        return False
    if parent_n == "/":
        return True
    return child_n == parent_n or child_n.startswith(parent_n.rstrip("/") + "/")


def _beets_setup_warnings(
    diagnostics: Dict[str, Any],
    music_path: str,
    downloads_path: str,
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Non-blocking Beets configuration warnings plus their fix actions.

    Every check is skipped when the running plugin cannot report the field
    ("unknown" from plugins older than 1.6.0), so an old plugin never
    produces a false warning.
    """
    warnings: List[Dict[str, Any]] = []
    actions: List[Dict[str, Any]] = []

    compat = diagnostics.get("engine_compatibility") if isinstance(diagnostics.get("engine_compatibility"), dict) else {}
    if compat.get("restart_required"):
        warnings.append({
            "id": "beets_restart_required",
            "severity": "warning",
            "message": str(compat.get("message") or "Restart Web Manager."),
        })


    library = diagnostics.get("beets_library") if isinstance(diagnostics.get("beets_library"), dict) else {}

    library_directory = library.get("library_directory")
    if isinstance(library_directory, str) and library_directory and library_directory != _UNKNOWN and music_path:
        if _norm_container_path(library_directory) != _norm_container_path(music_path):
            warnings.append({
                "id": "music_root_mismatch",
                "severity": "warning",
                "message": (
                    f"Beets reports its library directory as {library_directory}, but Web Manager's "
                    f"MUSIC_ROOT is {music_path}. Both containers must see the library at the same "
                    "container path; set MUSIC_ROOT or the Beets 'directory' so they match."
                ),
            })

    import_roots = library.get("import_roots")
    if isinstance(import_roots, list) and import_roots and downloads_path:
        if not any(_path_is_within(downloads_path, str(root)) for root in import_roots):
            warnings.append({
                "id": "downloads_root_not_import_root",
                "severity": "warning",
                "message": (
                    f"Web Manager's DOWNLOADS_ROOT {downloads_path} is not under any Beets import root "
                    f"({', '.join(str(r) for r in import_roots)}). Imports from it will be rejected by "
                    "the webmanager plugin; mount downloads at the same path in both containers or add "
                    "it to webmanager.import_roots."
                ),
            })

    return warnings, actions


def _library_path_warning(scan: bool = False) -> List[Dict[str, Any]]:
    """C7: a warning when Beets' stored item paths are outside MUSIC_ROOT.

    Reads the last library reconcile's diagnostics; ``scan`` (setup
    completion) reads the item paths from Beets when no reconcile ran yet.
    Read-only: Beets paths are never rewritten."""
    try:
        from backend.library_cache import library_cache
        diag = (library_cache.snapshot()[0] or {}).get("path_diagnostics")
        if diag is None and scan:
            from backend.app_runtime import MUSIC_ROOT
            from backend.beets_adapter import beets_adapter
            from backend.library_paths import diagnose_paths
            diag = diagnose_paths(beets_adapter.list_item_paths(), str(MUSIC_ROOT))
    except Exception as exc:  # diagnostics never block setup
        app.logger.warning("Library path check skipped: %s", type(exc).__name__)
        return []
    if not diag or diag.get("ok", True):
        return []
    return [{"id": "library_paths_outside_music_root", "severity": "warning", "message": str(diag.get("message") or "")}]


def _build_setup_status_payload() -> Dict[str, Any]:
    beets_config_path, config_path_error = _checked_beets_config_path()
    diagnostics = _beets_plugin_diagnostics(beets_config_path)
    remote_paths = diagnostics.get("paths") if isinstance(diagnostics.get("paths"), dict) else {}

    # Every path check is a local check of THIS container's mounts and is
    # computed whether or not stock Beets answered (BI-7).
    local_paths = remote_paths if remote_paths else _local_paths_report(beets_config_path)
    config_check = dict(local_paths["config"])
    music_check = dict(local_paths["music_library"])
    downloads_check = dict(local_paths["downloads"])
    config_file_report = dict(local_paths["beets_config"])
    if config_path_error:
        # Provisioning and the config editors refuse this path: not usable.
        config_file_report["exists"] = False
        config_file_report["error"] = config_path_error
    beets_config_exists = bool(config_file_report.get("exists"))
    beets_config_report_path = str(config_file_report.get("path") or beets_config_path)
    beets_reachable = bool(diagnostics.get("available"))

    # Gate on availability: the plugin reports a path only from 1.30.0, so
    # an older plugin's empty path must not read as missing.
    fpcalc_available = bool(diagnostics.get("fpcalc_available"))
    fpcalc_state = str(diagnostics.get("fpcalc_state") or ("available" if fpcalc_available else "missing"))
    fpcalc_path = str(diagnostics.get("fpcalc_path") or "") if fpcalc_available else ""
    ffmpeg_path = diagnostics.get("ffmpeg_path") if diagnostics.get("ffmpeg_available") else ""

    from backend.matching_service import _ai_api_key
    ai_configured = bool(_ai_api_key())  # a key that belongs to AI_BASE_URL (#523)
    integrations = {
        "ai": _integration_status(
            configured=ai_configured,
            state="configured" if ai_configured else "not_configured",
            note="Optional provider configured." if ai_configured else (
                "Optional - not configured." if not any(
                    os.environ.get(name, "").strip()
                    for name in ("OPENAI_API_KEY", "OPENROUTER_API_KEY", "AI_API_KEY"))
                else "No AI key set belongs to AI_BASE_URL. Enter an API key for this AI endpoint in Settings."),
        ),
        "musicbrainz": _musicbrainz_integration_status(diagnostics),
        "acoustid": _acoustid_integration_status(diagnostics, fpcalc_available),
        "discogs": _plugin_integration_status(
            "discogs",
            diagnostics,
            token_configured=bool(diagnostics.get("discogs_token_configured")),
            note="Set DISCOGS_TOKEN or DISCOGS_USER_TOKEN to enable Discogs candidates.",
        ),
        "lastgenre": _plugin_integration_status("lastgenre", diagnostics),
        "listenbrainz": _plugin_integration_status(
            "listenbrainz",
            diagnostics,
            token_configured=bool(diagnostics.get("listenbrainz_token_configured")),
            note="Set LISTENBRAINZ_TOKEN to enable ListenBrainz submission.",
        ),
        "discpath": _plugin_integration_status(
            "discpath",
            diagnostics,
            note="User plugins load from /config/beetsplug before bundled plugins in /opt/beets-web-manager-agent/beetsplug.",
        ),
        "fetchart": _fetchart_integration_status(diagnostics),
        "embedart": _plugin_integration_status(
            "embedart",
            diagnostics,
            note="EmbedArt plugin embeds artwork files directly into audio file tags.",
        ),
        "scrub": _plugin_integration_status(
            "scrub",
            diagnostics,
            note="Scrub plugin strips unwanted tags prior to writing official Beets metadata.",
        ),
        "zero": _plugin_integration_status(
            "zero",
            diagnostics,
            note="Zero plugin nulls out selected fields upon import.",
        ),
        "ftintitle": _plugin_integration_status(
            "ftintitle",
            diagnostics,
            note="FtInTitle plugin moves featured artist names into track titles.",
        ),
        "mbsync": _plugin_integration_status(
            "mbsync",
            diagnostics,
            note="MBSync plugin fetches updated release/recording metadata from MusicBrainz.",
        ),
        "bpsync": _plugin_integration_status(
            "bpsync",
            diagnostics,
            note="BPSync plugin syncs Beatport metadata.",
        ),
        "replaygain": _replaygain_integration_status(diagnostics, ffmpeg_path),
        "plex": _integration_status(
            configured=_plex_integration_configured(),
            note="Application Plex workflow; no default Beets plexsync plugin is required.",
        ),
        "lidarr": _integration_status(
            configured=bool(os.environ.get("LIDARR_URL") and os.environ.get("LIDARR_API_KEY")),
        ),
        "slskd": _integration_status(
            configured=bool(os.environ.get("SLSKD_URL") and (os.environ.get("SLSKD_API_KEY") or os.environ.get("SLSKD_API_KEY_FILE"))),
        ),
    }
    for key, entry in integrations.items():
        if isinstance(entry, dict):
            entry["category"] = "service" if key in _SERVICE_INTEGRATION_KEYS else "beets_plugin"

    blocking = []
    if not beets_reachable:
        # One primary reason while Beets is unavailable; everything that
        # depends on it (plugins, fpcalc, compatibility) is unknown, not failed.
        remote_error = str(diagnostics.get("remote_error") or "unavailable")
        blocking.append(
            f"Beets inside Web Manager is unavailable ({remote_error}) - see the beets codes in "
            "/api/health and docs/TROUBLESHOOTING.md, fix the cause, and restart Web Manager"
        )
    if not config_check["writable"]:
        blocking.append(f"Cannot write to config directory {config_check['path']}")
    if not music_check["readable"]:
        blocking.append(
            f"Music library path {music_check['path']} is not accessible - mount the library there "
            "or set MUSIC_ROOT to where it is mounted in the Web Manager container"
        )
    if not downloads_check["writable"]:
        blocking.append(
            f"Cannot write to downloads/staging path {downloads_check['path']} - mount your downloads "
            "folder there or set DOWNLOADS_ROOT to where it is mounted in the Web Manager container"
        )
    if downloads_check.get("path") and music_check.get("path") and config_layers.unsafe_root_reason(
            downloads_check["path"], music_check["path"]):
        # Fail closed: such a DOWNLOADS_ROOT is left out of every allowlist.
        blocking.append(config_layers.UNSAFE_DOWNLOADS_ROOT_MESSAGE)
    if config_path_error:
        blocking.append(config_path_error)
    elif not beets_config_exists:
        blocking.append(
            f"Beets config not found at {beets_config_report_path} - copy config.yaml.example to config.yaml"
        )
    if beets_reachable:
        # Only a "missing" state blocks; "unknown" (Beets unreachable) never does.
        if fpcalc_state == "missing":
            blocking.append("fpcalc (chromaprint) not found on PATH — AcoustID fingerprinting will not work")
        if diagnostics.get("plugin_loader_ok") and "musicbrainz" not in (diagnostics.get("loaded_plugins") or []):
            blocking.append(_MUSICBRAINZ_NOT_LOADED)
        if beets_config_exists and diagnostics.get("plugin_verification_failed"):
            blocking.append(_PLUGIN_VERIFICATION_NOT_RUN)
        elif beets_config_exists and not diagnostics.get("plugin_loader_ok"):
            blocking.append(
                "Beets plugin loader did not complete successfully — see beets.plugin_loader_error for details."
            )
        engine_compat = diagnostics.get("engine_compatibility") if isinstance(diagnostics.get("engine_compatibility"), dict) else {}
        if engine_compat and not engine_compat.get("compatible", True):
            compat_msg = engine_compat.get("message") or "Beets engine compatibility mismatch."
            blocking.append(f"Beets engine compatibility mismatch: {compat_msg}")

    warnings, actions = (
        _beets_setup_warnings(diagnostics, str(music_check.get("path") or ""), str(downloads_check.get("path") or ""))
        if beets_reachable
        else ([], [])
    )
    warnings.extend(_library_path_warning())
    if config_path_error:
        warnings.insert(0, {
            "id": "beets_config_path_invalid",
            "severity": "warning",
            "message": config_path_error,
        })

    ready = not blocking
    demo_mode = os.environ.get("DEMO_MODE", "0").strip().lower() in ("1", "true", "yes", "on")
    try:
        from app import (
            _auth_secret_is_usable,
            _browser_password_is_usable,
            _security_auth_token,
            _security_auth_password,
            _security_auth_username,
            _first_run_setup_required,
            _GENERATED_AUTH_TOKEN_FILE,
            _INITIAL_BROWSER_PASSWORD_FILE,
        )
        token_configured = _auth_secret_is_usable(_security_auth_token())
        password_configured = _browser_password_is_usable(_security_auth_password())
        token_auto_generated = token_configured and _GENERATED_AUTH_TOKEN_FILE.exists()
        password_auto_generated = password_configured and _INITIAL_BROWSER_PASSWORD_FILE.exists()
        username = _security_auth_username()
        first_run_req = _first_run_setup_required()
    except ImportError:
        token_configured = _fallback_auth_secret_usable(
            config_layers.legacy_env_value("BEETS_WEB_AUTH_TOKEN")
        )
        password_configured = _fallback_auth_secret_usable(os.environ.get("BEETS_WEB_PASSWORD", ""))
        token_auto_generated = token_configured and _FALLBACK_AUTH_TOKEN_FILE.exists()
        password_auto_generated = False
        username = os.environ.get("BEETS_WEB_USERNAME", "admin").strip() or "admin"
        first_run_req = not password_configured
    auth_status = {
        "token_configured": token_configured,
        "token_auto_generated": token_auto_generated,
        "password_configured": password_configured,
        "password_auto_generated": password_auto_generated,
        "username": username,
        "first_run_required": first_run_req,
    }

    try:
        if config_path_error:  # SEC-237-3: never verify a refused path
            raise RuntimeError("Beets config path refused; plugin verification skipped")
        from backend.beets_plugins import verify_all_plugins
        plugins_report = verify_all_plugins(
            beets_config_path.parent,
            config_file=beets_config_path,
            loaded_plugins=diagnostics.get("loaded_plugins"),
            available_binaries={
                "fpcalc": bool(diagnostics.get("fpcalc_available")),
                "ffmpeg": bool(diagnostics.get("ffmpeg_available")),
            },
        )
    except Exception as ex:
        app.logger.warning("Plugin verification failed in status payload: %s", type(ex).__name__)
        # #892 G6: unverified is not healthy (as in _beets_plugin_diagnostics, N-c).
        plugins_report = {
            "ok": False,
            "all_required_healthy": False,
            "verification_failed": True,
            "required_count": 0,
            "required_healthy_count": 0,
            "plugins": [],
            "categories": {"required": [], "optional": [], "integration": []},
            "summary": {"total": 0, "healthy": 0, "errors": []},
        }
        if _PLUGIN_VERIFICATION_NOT_RUN not in blocking:
            blocking.append(_PLUGIN_VERIFICATION_NOT_RUN)
        ready = False

    redacted_plugins_report = _redact_plugins_report(plugins_report)

    return {
        "ok": True,
        "status": "ready" if ready else "warning",
        "version": _APP_VERSION,
        "revision": _APP_REVISION,
        "demo_mode": demo_mode,
        "setup_complete": _SETUP_COMPLETE_MARKER.exists(),
        "first_run": {
            "required": first_run_req,
        },
        "blocking_reasons": blocking,
        "warnings": warnings,
        "actions": actions,
        "paths": {
            "config": config_check,
            "music_library": music_check,
            "downloads": downloads_check,
            "beets_config": config_file_report,
        },
        "fpcalc": {"available": fpcalc_available, "path": fpcalc_path, "state": fpcalc_state},
        "settings_migration": config_layers.read_migration_report(_SETUP_ENV_FILE),
        "beets": diagnostics,
        "plugins": redacted_plugins_report,
        "plugins_ready": bool(plugins_report.get("all_required_healthy", False)),
        "auth": auth_status,
        "integrations": integrations,
        # No "settings": this endpoint is unauthenticated and nothing read it;
        # saved settings are only served (masked) by GET /api/setup/settings.
    }


@app.get("/api/setup/status")
def setup_status():
    """Readiness snapshot, single-flight cached for _STATUS_CACHE_TTL_SECONDS.

    The whole check-build-store sequence runs under one lock so N concurrent
    requests past the TTL trigger exactly one upstream rebuild against the
    control agent, not N of them (no cache-stampede thundering herd). Uses
    time.monotonic() so a wall-clock adjustment (NTP, DST, manual change)
    can never make the cache look older or younger than it really is.

    A failed rebuild serves the last-known snapshot marked "stale": true
    (bounded by _STATUS_CACHE_MAX_STALE_SECONDS) instead of either wiping out
    a still-useful snapshot or silently reporting it as fresh/healthy
    forever. Past that bound, or with no prior snapshot at all, a failed
    rebuild is a hard 503 -- never a masked 200.
    """
    global _STATUS_CACHE_DATA, _STATUS_CACHE_TS
    force = request.args.get("refresh", "0") == "1" or request.args.get("force", "0") == "1"

    with _STATUS_CACHE_LOCK:
        now = time.monotonic()
        if not force and _STATUS_CACHE_DATA is not None and (now - _STATUS_CACHE_TS) < _STATUS_CACHE_TTL_SECONDS:
            res = dict(_STATUS_CACHE_DATA)
            res["cached"] = True
            res["stale"] = False
            res["cache_age_seconds"] = round(now - _STATUS_CACHE_TS, 2)
            return jsonify(res)

        try:
            payload = _build_setup_status_payload()
        except Exception as ex:
            # SEC-002 CodeQL repository-wide closure finding:
            # _build_setup_status_payload() aggregates config/plugin/path/
            # integration diagnostics from many sources (file reads, beets
            # plugin probes, provider connectivity checks) -- a genuinely
            # broad except whose exception text must never reach the client
            # unsanitized, matching the established pattern already applied
            # elsewhere in this file (setup_save_env/setup_test_ai/etc.,
            # SEC-002 Wave 2).
            app.logger.warning("setup_status rebuild failed: %s: %s", type(ex).__name__, ex)
            has_prior = _STATUS_CACHE_DATA is not None
            age = (now - _STATUS_CACHE_TS) if has_prior else None
            if has_prior and age < _STATUS_CACHE_MAX_STALE_SECONDS:
                res = dict(_STATUS_CACHE_DATA)
                res["cached"] = True
                res["stale"] = True
                res["cache_age_seconds"] = round(age, 2)
                res["refresh_error"] = "Could not refresh setup status."
                return jsonify(res)
            return jsonify({"error": "Could not build setup status.", "status": "failed"}), 503

        _STATUS_CACHE_DATA = payload
        _STATUS_CACHE_TS = now
        res = dict(payload)
        res["cached"] = False
        res["stale"] = False
        res["cache_age_seconds"] = 0.0
        return jsonify(res)


@app.get("/api/setup/diagnostics")
def setup_diagnostics():
    """Explicit fresh setup diagnostics report: always bypasses the cache and
    rebuilds from the live control agent (unlike /api/setup/status, which
    previously called through to this same cached path despite the docstring
    promising otherwise), then re-primes the cache with the fresh result so
    the next /api/setup/status call is also fresh."""
    global _STATUS_CACHE_DATA, _STATUS_CACHE_TS
    try:
        payload = _build_setup_status_payload()
    except Exception as ex:
        # SEC-002 CodeQL repository-wide closure finding: same broad-except
        # sanitization as setup_status() above.
        app.logger.warning("setup_diagnostics rebuild failed: %s: %s", type(ex).__name__, ex)
        return jsonify({"error": "Could not build setup diagnostics.", "status": "failed"}), 503
    with _STATUS_CACHE_LOCK:
        _STATUS_CACHE_DATA = payload
        _STATUS_CACHE_TS = time.monotonic()
    res = dict(payload)
    res["cached"] = False
    res["stale"] = False
    res["cache_age_seconds"] = 0.0
    return jsonify(res)


@app.get("/api/setup/env")
def setup_get_env():
    """Return editable .env metadata with secret values masked."""
    return jsonify(_setup_env_payload())


@app.get("/api/setup/config-overview")
def setup_config_overview():
    """Read-only Configuration Overview (#753 D1): where each setting comes
    from (effective source/layer), whether a change needs a restart, whether
    it is operator-only, and a redacted value status. Auth-gated by the global
    before_request guard like the other /api/setup routes. Never returns a
    secret value or a host filesystem path."""
    return jsonify(_config_overview_payload())


@app.post("/api/setup/env")
def setup_save_env():
    """Persist setup-managed environment variables to a .env-style file.

    Blank secret fields are ignored unless the key is explicitly listed in
    `clear`, so password inputs do not accidentally erase credentials.
    """
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "expected a JSON object"}), 400
    raw_updates = payload.get("variables") or {}
    raw_clear = payload.get("clear") or []
    if not isinstance(raw_updates, dict) or not isinstance(raw_clear, list):
        return jsonify({"ok": False, "error": "expected variables object and clear list"}), 400

    updates: Dict[str, str] = {}
    _, stored_env, _ = _load_env_file()
    for key, raw_value in raw_updates.items():
        key = str(key)
        value = "" if raw_value is None else str(raw_value)
        # GET returns secrets as _SECRET_MASK; posting that echo back must
        # never replace the saved value (#522). Clearing uses `clear`.
        if _is_secret_env(key) and (value == _SECRET_MASK or (value == "" and key not in raw_clear)):
            continue
        if _is_redacted_url_echo(key, value.strip(), (str(stored_env.get(key, "")).strip(), config_layers.legacy_env_value(key).strip())):
            continue
        updates[key] = value
    clear = [str(key) for key in raw_clear]
    if "BEETS_WEB_AUTH_TOKEN" in updates or "BEETS_WEB_AUTH_TOKEN" in clear:
        return jsonify({"ok": False, "error": AUTH_TOKEN_MANAGED_MESSAGE, "code": "auth_token_managed"}), 400
    if not updates and not clear:
        return jsonify(_setup_env_payload({
            "saved": [],
            "backup_path": "",
            "process_applied": False,
        }))
    try:
        backup_path = _write_env_file(updates, clear)
    except ValueError as ex:
        return jsonify({"ok": False, "error": str(ex)}), 400
    except Exception as ex:
        app.logger.warning("Could not save environment file: %s", type(ex).__name__)
        return jsonify({"ok": False, "error": "Could not save environment file."}), 500
    _invalidate_setup_status_cache()
    return jsonify(_setup_env_payload({
        "saved": sorted(set(updates) | set(clear)),
        "backup_path": backup_path,
        "process_applied": True,
    }))


_REVEAL_AUTH_WINDOW_SECONDS = 300  # 5 minutes


def _reveal_reauth_applicable() -> bool:
    """Whether an extra password-confirmation gate applies to secret reveal
    at all for this install. Only real when a usable browser password
    exists -- a token/headless-only install (no browser credentials
    configured) has nothing extra to confirm, so it is never asked for one.
    Every reveal request still requires the normal authenticated admin
    session/bearer token already enforced for this whole route family; this
    only adds a second factor for the browser-password auth mode, where a
    stolen/left-open session cookie alone would otherwise be enough."""
    try:
        from app import _browser_password_is_usable, _security_auth_password
    except ImportError:
        return False
    try:
        return bool(_browser_password_is_usable(_security_auth_password()))
    except Exception:
        return False


def _reveal_authorized() -> bool:
    if not _reveal_reauth_applicable():
        return True
    try:
        from flask import session
        until = session.get("reveal_authorized_until")
        return bool(until and float(until) > time.time())
    except Exception:
        return False


@app.post("/api/setup/env/reveal-auth")
def setup_env_reveal_auth():
    """Confirm the current administrator password before allowing secret
    reveal, and open a short reveal-authorization window on this session so
    the operator is not re-prompted for every individual field. Only
    applies when this install actually has a browser password configured
    (see _reveal_reauth_applicable) -- never asked on a token/headless-only
    install, matching the application's existing auth modes."""
    csrf_failure = _setup_csrf_failure()
    if csrf_failure is not None:
        return csrf_failure

    if not _reveal_reauth_applicable():
        # _reveal_authorized() never consults the session in this mode
        # (token/headless install, no browser password to confirm) -- no
        # session write needed here either.
        return jsonify({"ok": True, "authorized": True})

    payload = request.get_json(silent=True) or {}
    failure = _confirm_reauth_password(payload.get("password") if isinstance(payload, dict) else None)
    if failure is not None:
        return failure
    return jsonify({"ok": True, "authorized": True})


def _confirm_reauth_password(supplied: Any):
    """Check the current browser password and open the reveal/re-auth window
    on this session. Returns an error response, or None on success."""
    try:
        from app import _verify_password, _auth_failure_rate_limit_response
    except ImportError:
        return jsonify({"ok": False, "error": "Reauthentication is not available."}), 503

    supplied = supplied if isinstance(supplied, str) else ""
    if not _verify_password(supplied):
        try:
            limited = _auth_failure_rate_limit_response()
            if limited is not None:
                return limited
        except Exception:
            pass
        return jsonify({"ok": False, "error": "Incorrect password."}), 401

    from flask import session
    session["reveal_authorized_until"] = time.time() + _REVEAL_AUTH_WINDOW_SECONDS
    return None


@app.post("/api/setup/env/<name>/reveal")
def setup_env_reveal(name: str):
    """Return the single, effective plaintext value for one revealable
    secret setting. Deliberately the ONLY place in this application that
    returns secret plaintext through the setup API -- /api/setup/env (GET
    and POST) always stays masked, matching every other secret field (see
    _resolve_secret_effective_value's own docstring). Requires the normal
    authenticated admin session, enforced in production by app.py's global
    before_request security boundary (this route is not in the public
    endpoint allowlist) plus, when this install has a browser password, a
    short-lived reveal authorization from POST .../reveal-auth above.
    """
    csrf_failure = _setup_csrf_failure()
    if csrf_failure is not None:
        return csrf_failure

    name = str(name or "").strip()
    meta = _SETTING_METADATA.get(name)
    if meta is None or not meta.get("secret"):
        return jsonify({"ok": False, "error": "Not a recognized secret setting."}), 404
    if not meta.get("revealable"):
        return jsonify({"ok": False, "error": "This value cannot be revealed."}), 403

    if not _reveal_authorized():
        return jsonify({
            "ok": False,
            "error": "Password confirmation required.",
            "reauth_required": True,
        }), 401

    try:
        value = _resolve_secret_effective_value(name)
    except Exception as ex:
        app.logger.warning("Secret reveal failed for %s: %s", name, type(ex).__name__)
        return jsonify({"ok": False, "error": "Could not retrieve the value."}), 500

    if value is None:
        return jsonify({"ok": False, "error": "Not configured.", "configured": False}), 404

    response = jsonify({"ok": True, "name": name, "value": value, "configured": True})
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return response


def _probe_targets_configured(supplied_url: str, configured_url: str) -> bool:
    """True when a setup probe calls the configured endpoint itself (no URL
    supplied, or the same endpoint), so its implicit outbound trust may
    apply; never for a different, caller-supplied URL."""
    from backend.security import same_endpoint_url
    if not configured_url:
        return False
    return not supplied_url or same_endpoint_url(supplied_url, configured_url)


@app.post("/api/setup/test/ai")
def setup_test_ai():
    """Live connectivity test against the configured (or posted) AI provider."""
    csrf_failure = _setup_csrf_failure()
    if csrf_failure is not None:
        return csrf_failure

    payload = request.get_json(silent=True) or {}
    from backend.auth_service import probe_may_use_stored_secret
    from backend.matching_service import _ai_provider
    configured_base_url, stored_key = _ai_provider()
    supplied_base_url = str(payload.get("base_url") or "").strip()
    base_url = supplied_base_url or configured_base_url
    model = payload.get("model") or os.environ.get("AI_MODEL") or "gpt-4o-mini"
    api_key = str(payload.get("api_key") or "").strip()
    if api_key and not supplied_base_url:
        # A typed key with a blank URL means OpenAI, as the wizard saves it;
        # never the provider inferred from other stored keys (#523).
        base_url = os.environ.get("AI_BASE_URL", "").strip() or "https://api.openai.com/v1"
    if not api_key and probe_may_use_stored_secret(supplied_base_url, configured_base_url):
        # SEC-1: a stored key is only ever sent to the operator-configured
        # endpoint, and only for an authenticated caller -- never to a
        # caller-supplied base_url, never during anonymous first-run setup,
        # and only the key that belongs to that endpoint (#523).
        api_key = stored_key
    if not api_key:
        return jsonify({"ok": False, "status": "not_configured",
                         "error": "No AI API key to test. Enter an API key for this AI endpoint in Settings and retry."}), 200
    try:
        base_parts = urllib.parse.urlsplit(base_url)
        base_host = (base_parts.hostname or "").rstrip(".").lower()
    except ValueError:
        # The error text quotes the netloc, password included: never surface it.
        return jsonify({"ok": False, "status": "failed", "error": "The AI base URL is not a valid URL."}), 200
    is_openai_host = base_host == "api.openai.com" or base_host.endswith(".api.openai.com")
    is_openrouter_host = base_host == "openrouter.ai" or base_host.endswith(".openrouter.ai")
    if (is_openai_host or is_openrouter_host) and base_parts.scheme.lower() != "https":
        # A provider key never goes over plain http (#535).
        return jsonify({"ok": False, "status": "failed",
                         "error": "The AI base URL for this provider must use https."}), 200
    try:
        req = urllib.request.Request(
            f"{base_url.rstrip('/')}/models/{model}" if is_openai_host else f"{base_url.rstrip('/')}/models",
            headers={"Authorization": f"Bearer {api_key}"},
        )
        trust = _probe_targets_configured(supplied_base_url, provider_boundary.configured_url("ai"))
        with provider_boundary.opened("ai", req, timeout=10, max_attempts=1, trust_configured=trust) as r:
            r.read()
        return jsonify({"ok": True, "status": "ready", "model": model})
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            error = "The AI provider rejected the API key. Verify the key, selected provider, base URL, and model."
        elif exc.code == 404:
            error = f"Model {model!r} was not found for this provider/account."
        else:
            error = f"AI provider returned HTTP {exc.code}."
        return jsonify({"ok": False, "status": "failed", "error": error}), 200
    except Exception as ex:
        app.logger.warning("AI provider connectivity test failed: %s", type(ex).__name__)
        block = provider_boundary.outbound_block(ex, "ai", base_url)
        if block:
            return jsonify({"ok": False, "status": "failed", **block}), 200
        return jsonify({"ok": False, "status": "failed",
                         "error": "Could not reach the AI provider."}), 200


@app.post("/api/setup/test/musicbrainz")
def setup_test_musicbrainz():
    """MusicBrainz needs no API key for lookups — this just confirms reachability
    and a well-formed User-Agent (MusicBrainz blocks generic/missing UAs)."""
    csrf_failure = _setup_csrf_failure()
    if csrf_failure is not None:
        return csrf_failure

    # #892 review 8: reaching musicbrainz.org proves nothing when Beets has not
    # loaded the musicbrainz plugin (no metadata source); say so, as acoustid does.
    diagnostics = _beets_plugin_diagnostics(_checked_beets_config_path()[0])
    mb_loaded = "musicbrainz" in (diagnostics.get("loaded_plugins") or [])
    if diagnostics.get("plugin_verification_failed"):
        # #892 QA N-3: verification never ran; nothing is known about the plugins.
        return jsonify({"ok": False, "status": "plugin_unknown",
                        "error": "Beets plugin verification could not run, so the MusicBrainz plugin state "
                                 "is unknown. See the log."})
    if not mb_loaded and (not diagnostics.get("remote_reachable") or diagnostics.get("plugin_loader_ok") is False):
        # #892 QA R4: plugin state unknown; reaching musicbrainz.org must not read as Connected.
        return jsonify({"ok": False, "status": "plugin_unknown",
                        "error": "Couldn't confirm the MusicBrainz plugin is loaded: the Beets engine "
                                 "is unreachable or its plugin loader failed. See Beets plugins below."})
    if diagnostics.get("plugin_loader_ok") is False:
        # #892 QA X1: musicbrainz loaded, but other plugins did not; never "connection successful".
        return jsonify({"ok": False, "status": "plugin_unknown",
                        "error": "The MusicBrainz plugin is loaded, but the Beets plugin loader reported a "
                                 "problem, so imports may not work. See Beets plugins below."})
    if not mb_loaded:
        return jsonify({"ok": False, "status": "plugin_disabled", "cause": diagnostics.get("musicbrainz_cause"),
                        "error": diagnostics.get("musicbrainz_note") or _MUSICBRAINZ_NOT_LOADED})

    try:
        req = urllib.request.Request(
            "https://musicbrainz.org/ws/2/release/?query=release:test&limit=1&fmt=json",
            headers={"User-Agent": "BeetsWebManager/1.0 (+https://github.com/)"},
        )
        with provider_boundary.opened("musicbrainz", req, timeout=10, max_attempts=1) as r:
            json.loads(r.read())
        return jsonify({"ok": True, "status": "ready"})
    except urllib.error.HTTPError as exc:
        if exc.code == 503:
            error = "MusicBrainz rate-limited this request (max ~1 req/sec per IP). Try again shortly."
        else:
            error = f"MusicBrainz returned HTTP {exc.code}."
        return jsonify({"ok": False, "status": "failed", "error": error}), 200
    except Exception as ex:
        app.logger.warning("MusicBrainz connectivity test failed: %s", type(ex).__name__)
        return jsonify({"ok": False, "status": "failed", "error": "Could not reach MusicBrainz."}), 200


# AcoustID web-service error codes (acoustid-server acoustid/api/errors.py).
# The lookup handler validates the client key (4) before it decodes the
# fingerprint (3) or duration (8), so 3/8 prove the key was accepted.
_ACOUSTID_PROBE_KEY_ACCEPTED_CODES = frozenset({3, 8})   # invalid fingerprint / invalid duration
_ACOUSTID_PROBE_KEY_REJECTED_CODES = frozenset({4})      # invalid API key
_ACOUSTID_PROBE_UNAVAILABLE_CODES = frozenset({5, 13})   # internal error / service unavailable
_ACOUSTID_PROBE_RATE_LIMITED_CODES = frozenset({14})     # too many requests


def _acoustid_error_code(data: Any) -> Optional[int]:
    """The numeric ``error.code`` of an AcoustID JSON body, or None."""
    if not isinstance(data, dict):
        return None
    error = data.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    if isinstance(code, bool):
        return None
    if isinstance(code, int):
        return code
    if isinstance(code, str) and code.strip().isdigit():
        return int(code.strip())
    return None


def _classify_acoustid_probe(http_status: Optional[int], data: Any) -> Dict[str, Any]:
    """Classify an AcoustID lookup answer by error code, then HTTP status.

    Never echoes provider text: every message is a fixed string here."""
    if isinstance(data, dict) and data.get("status") == "ok":
        return {"ok": True, "status": "ready"}
    code = _acoustid_error_code(data)
    if code in _ACOUSTID_PROBE_KEY_ACCEPTED_CODES:
        return {"ok": True, "status": "ready"}
    if code in _ACOUSTID_PROBE_KEY_REJECTED_CODES:
        return {"ok": False, "status": "failed", "reason": "auth_failed",
                "error": "AcoustID API key was rejected."}
    if code in _ACOUSTID_PROBE_UNAVAILABLE_CODES:
        return {"ok": False, "status": "failed", "reason": "unavailable",
                "error": "AcoustID service unavailable. Try again later."}
    if code in _ACOUSTID_PROBE_RATE_LIMITED_CODES:
        return {"ok": False, "status": "failed", "reason": "rate_limited",
                "error": "AcoustID rate limited the request. Try again later."}
    if code is None and http_status == 429:
        return {"ok": False, "status": "failed", "reason": "rate_limited",
                "error": "AcoustID rate limited the request. Try again later."}
    if code is None and http_status is not None and http_status >= 500:
        return {"ok": False, "status": "failed", "reason": "unavailable",
                "error": "AcoustID service unavailable. Try again later."}
    if code is not None:
        return {"ok": False, "status": "failed", "reason": "provider_error",
                "error": f"AcoustID returned an unexpected error (code {code})."}
    return {"ok": False, "status": "failed", "reason": "bad_response",
            "error": "AcoustID returned an unexpected response."}


@app.post("/api/setup/test/acoustid")
def setup_test_acoustid():
    """Distinguish Beets-engine fingerprint readiness from API-key validity."""
    csrf_failure = _setup_csrf_failure()
    if csrf_failure is not None:
        return csrf_failure

    payload = request.get_json(silent=True) or {}
    from helpers_mb import ACOUSTID_NOT_CONFIGURED_MESSAGE, acoustid_api_key
    api_key = str(payload.get("api_key") or "").strip() or acoustid_api_key()
    diagnostics = _beets_plugin_diagnostics(_checked_beets_config_path()[0])
    capabilities = diagnostics.get("capabilities") if isinstance(diagnostics.get("capabilities"), dict) else {}
    acoustid_cap = capabilities.get("acoustid_lookup") if isinstance(capabilities.get("acoustid_lookup"), dict) else {}
    result: Dict[str, Any] = {
        "remote_reachable": bool(diagnostics.get("remote_reachable")),
        "fpcalc_available": bool(acoustid_cap.get("fpcalc_available", diagnostics.get("fpcalc_available"))),
        "fpcalc_path": str(diagnostics.get("fpcalc_path") or ""),
        "chroma_loaded": bool(acoustid_cap.get("chroma_loaded") or "chroma" in diagnostics.get("loaded_plugins", [])),
        "pyacoustid_available": bool(acoustid_cap.get("pyacoustid_available", diagnostics.get("pyacoustid_available"))),
    }
    if not result["remote_reachable"]:
        result.update({"ok": False, "status": "failed", "error": "Beets control agent is unavailable."})
        return jsonify(result), 200
    if not result["chroma_loaded"]:
        result.update({"ok": False, "status": "plugin_disabled", "error": "Beets chroma plugin is not enabled in the engine."})
        return jsonify(result), 200
    if not result["fpcalc_available"]:
        result.update({"ok": False, "status": "missing_dependency", "error": "fpcalc (Chromaprint) is not available in the Beets engine."})
        return jsonify(result), 200
    if not result["pyacoustid_available"]:
        result.update({"ok": False, "status": "missing_dependency", "error": "pyacoustid is not available in the Beets engine."})
        return jsonify(result), 200
    if not api_key:
        # IA-12: there is no built-in fallback key; lookups need the
        # operator's own application key.
        result.update({"ok": False, "status": "not_configured", "reason": "not_configured",
                       "error": ACOUSTID_NOT_CONFIGURED_MESSAGE})
        return jsonify(result), 200
    try:
        params = urllib.parse.urlencode({
            "client": api_key, "format": "json",
            "duration": "1", "fingerprint": "AQAAA0mUaEkSRZEeJk-eHtWMh4",
        })
        req = urllib.request.Request(f"https://api.acoustid.org/v2/lookup?{params}")
        http_status: Optional[int] = 200
        try:
            with provider_boundary.opened("acoustid", req, timeout=10, max_attempts=1) as r:
                raw = r.read()
        except urllib.error.HTTPError as http_err:
            # provider_boundary re-raises the original HTTPError; AcoustID puts
            # its error code in the body of 400/429/5xx answers.
            http_status = http_err.code
            try:
                raw = http_err.read() or b""
            except Exception:
                raw = b""
            finally:
                http_err.close()
        try:
            data: Any = json.loads(raw) if raw else None
        except ValueError:
            data = None
        outcome = _classify_acoustid_probe(http_status, data)
        probe_code = _acoustid_error_code(data)
        if not outcome["ok"] and (probe_code == 6 or (probe_code is None and http_status in (401, 403))):
            # IA-11: code 6 (invalid user key) and a bare 401/403 are key
            # rejections, not "unexpected" provider errors.
            outcome = {"ok": False, "status": "failed", "reason": "auth_failed",
                       "error": "AcoustID API key was rejected."}
        if not outcome["ok"]:
            app.logger.warning("AcoustID connectivity test failed: http=%s code=%s reason=%s",
                               http_status, _acoustid_error_code(data), outcome.get("reason"))
        result.update(outcome)
    except Exception as ex:
        app.logger.warning("AcoustID connectivity test failed: %s", type(ex).__name__)
        result.update({"ok": False, "status": "failed", "reason": "unreachable",
                       "error": "Could not reach AcoustID."})
    return jsonify(result), 200


@app.post("/api/setup/test/plex")
def setup_test_plex():
    csrf_failure = _setup_csrf_failure()
    if csrf_failure is not None:
        return csrf_failure

    payload = request.get_json(silent=True) or {}
    from backend.auth_service import probe_may_use_stored_secret
    from backend.plex_service import _plex_failure, _plex_settings
    # Same resolution as every Plex workflow: env, then the Beets config.yaml
    # plex: stanza (#7).
    plex_settings = _plex_settings()
    configured_plex_url = (plex_settings.get("url") or "").strip()
    supplied_plex_url = str(payload.get("url") or "").strip()
    plex_url = (supplied_plex_url or configured_plex_url).rstrip("/")
    plex_token = str(payload.get("token") or "").strip()
    if not plex_token and configured_plex_url and probe_may_use_stored_secret(supplied_plex_url, configured_plex_url):
        # SEC-1: the stored PLEX_TOKEN only ever goes to the configured
        # PLEX_URL, and only for an authenticated caller.
        plex_token = plex_settings.get("token") or ""
    if not plex_url or not plex_token:
        return jsonify({"ok": False, "status": "not_configured",
                         "error": "A Plex URL and token are both required to test Plex. Enter the token for this URL, or set PLEX_URL and PLEX_TOKEN."}), 200
    try:
        req = urllib.request.Request(f"{plex_url}/library/sections", headers={"X-Plex-Token": plex_token})
        # The configured Plex URL's implicit outbound trust never extends to
        # a URL the caller typed (this endpoint is public during first run).
        trust = _probe_targets_configured(supplied_plex_url, provider_boundary.configured_url("plex"))
        with provider_boundary.opened("plex", req, timeout=10, max_attempts=1, trust_configured=trust) as r:
            body = r.read()
        libraries = []
        try:
            import xml.etree.ElementTree as ET
            root = ET.fromstring(body)
            libraries = [d.get("title") for d in root.findall("Directory") if d.get("type") == "artist"]
        except Exception:
            pass
        return jsonify({"ok": True, "status": "ready", "music_libraries": libraries})
    except Exception as ex:
        failure = _plex_failure(ex, plex_url)
        app.logger.warning("Plex connectivity test failed: %s (%s)", failure["reason"], type(ex).__name__)
        return jsonify({"ok": False, "status": "failed", **failure}), 200


@app.get("/api/setup/settings")
def setup_get_settings():
    record = _load_settings_record()
    settings = dict(record.get("settings") or {})
    return jsonify({"ok": True, "revision": record.get("revision"),
                    "settings": _mask_secret_settings(settings)})


@app.post("/api/setup/settings")
def setup_save_settings():
    """Persist wizard-configured values that don't have a dedicated env var
    (e.g. selected AI model). Real secrets should be set via .env / Docker
    secrets, not through this endpoint -- this file is not treated as a secret
    store, only as a record of non-secret selections."""
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "expected a JSON object"}), 400
    expected_revision = payload.pop("expected_revision", None)
    store, relative_name = _settings_store_for_target()
    record = store.read_text_record(relative_name)
    if record.get("exists") and not expected_revision:
        return jsonify({"ok": False, "error": "expected_revision is required", "code": "settings_missing_revision"}), 428
    settings = dict(json.loads(record.get("content") or "{}"))
    # GET masks secret fields; a round-tripped mask keeps the stored value (#522).
    try:
        settings.update(_restore_masked_setting(payload, settings, top=True))
    except ValueError as ex:
        return jsonify({"ok": False, "error": str(ex), "code": "settings_unmatched_mask"}), 400
    try:
        result = store.save_json(relative_name, settings, is_secret=False, expected_revision=expected_revision)
    except WebManagerConfigStoreConflictError:
        return jsonify({"ok": False, "error": "settings changed; reload before saving", "code": "settings_revision_conflict"}), 409
    except WebManagerConfigStoreError:
        return jsonify({"ok": False, "error": "Could not save settings", "code": "settings_save_failed"}), 500
    return jsonify({"ok": True, "revision": result.get("revision")})


@app.post("/api/setup/auth-token/regenerate")
def setup_regenerate_auth_token():
    """Generate a fresh BEETS_WEB_AUTH_TOKEN and persist it, both to the
    editable .env file (so it's visible/masked like any other secret in the
    System page) and to the dedicated auto-generation file app.py's startup
    bootstrap reads (so a future restart with no other config still finds a
    usable token instead of silently locking itself out again).

    The plaintext value is returned exactly once, here, at generation time --
    it is never included in any other response (GET /api/setup/env always
    masks it, matching every other secret field).

    Needs a fresh password re-auth when a browser password exists: either an
    open reveal window (POST /api/setup/env/reveal-auth) or `password` in the
    body. A session alone must not mint a bearer credential that outlives a
    password change. Token-only installs (no browser password) are not asked,
    the same rule as reveal, so they can still rotate with the current token.
    """
    if not _reveal_authorized():
        payload = request.get_json(silent=True)
        supplied = payload.get("password") if isinstance(payload, dict) else None
        if not supplied:
            return jsonify({
                "ok": False,
                "error": "Confirm your current password to regenerate the API token.",
                "code": "reauth_required",
            }), 401
        failure = _confirm_reauth_password(supplied)
        if failure is not None:
            return failure
    try:
        from app import generate_secure_auth_token, _GENERATED_AUTH_TOKEN_FILE
        token = generate_secure_auth_token()
        token_file = _GENERATED_AUTH_TOKEN_FILE
    except ImportError:
        token = secrets.token_urlsafe(32)
        token_file = _FALLBACK_AUTH_TOKEN_FILE
    try:
        backup_path = _write_env_file({"BEETS_WEB_AUTH_TOKEN": token}, [])
    except ValueError as ex:
        return jsonify({"ok": False, "error": str(ex)}), 400
    except Exception as ex:
        app.logger.warning("Could not save environment file: %s", type(ex).__name__)
        return jsonify({"ok": False, "error": "Could not save environment file."}), 500
    try:
        from app import _persist_file_atomically
        _persist_file_atomically(token_file, token)
    except Exception:
        pass
    _invalidate_setup_status_cache()
    return jsonify({
        "ok": True,
        "token": token,
        "warning": "Save this token now — it will not be shown again.",
        "backup_path": backup_path,
    })


_FIRST_RUN_LOCK = threading.Lock()


def _claim_setup_completion_marker() -> bool:
    """Atomically claim the setup-completion marker in Web Manager storage."""
    try:
        store, relative_name = _config_store_for_target(_SETUP_COMPLETE_MARKER)
        rec = store.read_text_record(relative_name)
        if rec.get("exists"):
            return False
        store.save_text(relative_name, "1", is_secret=True, expected_revision=None)
        return True
    except WebManagerConfigStoreConflictError:
        return False
    except Exception as ex:
        try:
            app.logger.error("Could not claim setup completion marker: %s", type(ex).__name__)
        except Exception:
            pass
        return False


def _migrate_legacy_setup_complete_if_established() -> None:
    """BUG-2 (v0.1.12): back-fill .setup_complete for installs that were
    established (a real admin credential exists and first-run is not
    required) before the two-step setup_first_run -> setup_complete flow
    existed, or that otherwise reached "claimed"/"legacy_established"
    browser-setup state without ever calling POST /api/setup/complete.

    _first_run_setup_required() already treats such installs as fully set
    up and never reopens first-run for them -- but the frontend's route
    guard (frontend/src/App.tsx) additionally gates on setup_complete
    specifically, so a real logged-in administrator on such an install was
    shown the First-Run Setup wizard instead of their dashboard on every
    visit. Confirmed live on the v0.1.11 TrueNAS production rollout (state
    was "legacy_established", .setup_complete had never been created) and
    corrected there by hand; this is the automatic version of that fix so
    it isn't a manual, one-off correction on every future affected install.

    Fail-closed: only acts when _has_explicit_browser_password() -- the
    same authoritative, freshly-reverified signal _first_run_setup_required()
    itself relies on, not merely a cached state-file string -- confirms a
    real, currently-usable credential exists right now. A fresh install,
    or an install whose credential has since been deleted/corrupted, is
    correctly left alone; first-run setup remains required for it. Uses
    the same O_CREAT|O_EXCL claim as setup_mark_complete() itself, so this
    is safe under concurrent worker/startup races and a no-op (not an
    error) on every later restart once the marker exists. Never touches
    username/password/token/Flask-secret/browser-setup-state files -- this
    only ever creates the completion marker, and only that.
    """
    if getattr(sys.modules.get("app"), "__routes_setup_test_stub__", False):
        return
    if _SETUP_COMPLETE_MARKER.exists():
        return
    try:
        from app import _browser_password_is_usable, _first_run_setup_required, _security_auth_password
    except ImportError:
        return
    try:
        if _first_run_setup_required():
            return
        # _has_explicit_browser_password() is deliberately NOT used here: it
        # checks the env var / file / persisted-hash paths but not the
        # legacy .initial_admin_password fallback, so it would wrongly
        # fail-closed on exactly the "legacy_established" installs this
        # migration exists for. _security_auth_password() resolves the
        # same full priority chain _first_run_setup_required()'s own
        # "claimed"/"legacy_established" state was originally derived
        # from (see _migrate_or_initialize_setup_state()), including that
        # fallback -- the complete, currently-effective credential.
        if not _browser_password_is_usable(_security_auth_password()):
            return
    except Exception:
        # Any failure evaluating the fail-closed evidence must not create
        # the marker -- an established install just retries this migration
        # on its next restart instead.
        return
    _claim_setup_completion_marker()


_migrate_legacy_setup_complete_if_established()


@app.post("/api/setup/first-run")
def setup_first_run():
    """Narrow bootstrap endpoint for initial browser credentials during first-run setup."""
    from app import (
        _first_run_setup_required,
        _password_requirements_unmet,
        _browser_password_is_usable,
        _persist_file_atomically,
        _cleanup_initial_browser_password_if_replaced,
        _set_browser_setup_state,
        _PERSISTED_BROWSER_USERNAME_FILE,
        _PERSISTED_BROWSER_PASSWORD_FILE,
        _csrf_request_allowed,
        _json_security_error,
    )

    if not _csrf_request_allowed():
        return _json_security_error(403, "CSRF check failed")

    with _FIRST_RUN_LOCK:
        if not _first_run_setup_required():
            if _SETUP_COMPLETE_MARKER.exists():
                return jsonify({"ok": False, "error": "Setup already completed"}), 409
            # #892 QA R1: the admin exists but setup is not finished yet.
            return jsonify({"ok": False, "code": "admin_already_created",
                            "error": "The administrator account was already created. Sign in with it "
                                     "and press Finish again to complete setup."}), 409

        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"ok": False, "error": "Invalid request body"}), 400

        allowed_keys = {"username", "password"}
        if any(k not in allowed_keys for k in payload.keys()):
            return jsonify({"ok": False, "error": "Only username and password may be provided"}), 400

        raw_user = payload.get("username", "")
        raw_pass = payload.get("password", "")

        if not isinstance(raw_user, str) or not isinstance(raw_pass, str):
            return jsonify({"ok": False, "error": "Username and password must be strings"}), 400

        username = raw_user.strip() or "admin"
        # #759: reject every char str.splitlines() treats as a line break
        # (incl. U+0085/U+2028/U+2029) plus the other C0 controls, so the
        # value persisted here is read back verbatim via .splitlines()[0] and
        # can never be silently truncated (stored username == login-effective
        # username). Same rule as setup_account below.
        if len(username) > 64 or re.search(r"[\r\n\x00-\x1f\x85\u2028\u2029]", username):
            return jsonify({"ok": False, "error": "Invalid username format"}), 400

        password = raw_pass.strip()
        unmet = _password_requirements_unmet(password)
        if unmet or not _browser_password_is_usable(password):
            msg = "Password does not meet requirements: " + ", ".join(unmet) if unmet else "Password is not usable"
            return jsonify({"ok": False, "error": msg, "unmet_requirements": unmet}), 400

        from werkzeug.security import generate_password_hash
        hashed_password = generate_password_hash(password)
        user_ok = _persist_file_atomically(_PERSISTED_BROWSER_USERNAME_FILE, username)
        pass_ok = _persist_file_atomically(_PERSISTED_BROWSER_PASSWORD_FILE, hashed_password)

        if not (user_ok and pass_ok):
            return jsonify({"ok": False, "error": "Failed to persist credentials to storage"}), 500

        # Credentials are already durable at this point. Persisting the
        # "claimed" marker must also succeed before we can report success --
        # if it fails, do NOT return 200 (an ambiguous/partial write must
        # never be reported as complete). The system stays safe either way:
        # _first_run_setup_required() also treats a persisted browser
        # password as claimed, so anonymous bootstrap will not reopen even
        # if this specific write failed -- but the caller must be told the
        # truth so an operator can investigate storage health.
        if not _set_browser_setup_state("claimed"):
            # Anonymous retry is generally NOT available here: the persisted
            # browser password already makes _first_run_setup_required()
            # false, so don't imply "retry" as an anonymous bootstrap path.
            return jsonify({
                "ok": False,
                "error": "Credentials were saved, but setup state could not be finalized. "
                         "Sign in with the credentials you just created, and check Web "
                         "Manager storage permissions.",
            }), 500

        _cleanup_initial_browser_password_if_replaced()
        # #603: first run -> materialise a curated starter Beets config.yaml if
        # the mounted /config has none yet. Write-only-when-absent and fail-safe
        # (never raises, never overwrites an existing config), so it cannot block
        # setup; config_missing clears on the next Beets engine start. Called
        # from this request handler (not at import or on every engine start) so
        # importing the app never pulls Beets in early and ordinary engine
        # starts stay config-less.
        from backend.beets_embedded import write_starter_config_if_missing
        write_starter_config_if_missing()
        from app import _stamp_session_epoch
        session.clear()
        session.permanent = True
        session["authenticated"] = True
        session["user"] = username
        _stamp_session_epoch()  # #759: bind this session to the current epoch
        _invalidate_setup_status_cache()

        return jsonify({"ok": True, "message": "First-run setup complete"})


@app.post("/api/setup/account")
def setup_account():
    """Authenticated change of the administrator browser credentials
    (username and/or password) from inside the app, so the owner never has
    to edit env and recreate the container to rotate them (#753 D2).

    Security: unlike the first-run bootstrap and the env editor, this
    endpoint REQUIRES the caller to re-enter the CURRENT password before any
    change is persisted -- an already-authenticated session alone is not
    sufficient. The current-password check reuses _verify_password, so it is
    rate-limited (a correct password while the IP/account bucket is
    exhausted is still refused -> 429) and every failure is recorded. CSRF is
    enforced both globally (app.py before_request) and here. This endpoint is
    deliberately NOT in _AUTH_PUBLIC_ENDPOINTS / the first-run allowlist, so
    the global boundary already requires an authenticated session to reach it.

    Persistence reuses the EXACT hash-at-rest + atomic-write path the
    first-run wizard uses: werkzeug generate_password_hash into
    .browser_password and the raw username into .browser_username via
    _persist_file_atomically. No password is ever logged or echoed."""
    from app import (
        _verify_password,
        _check_password_value,
        _auth_failure_rate_limit_response,
        _password_requirements_unmet,
        _browser_password_is_usable,
        _persist_file_atomically,
        _cleanup_initial_browser_password_if_replaced,
        _security_auth_username,
        _PERSISTED_BROWSER_USERNAME_FILE,
        _PERSISTED_BROWSER_PASSWORD_FILE,
        _csrf_request_allowed,
        _json_security_error,
        _bump_session_epoch,
        _stamp_session_epoch,
    )

    if not _csrf_request_allowed():
        return _json_security_error(403, "CSRF check failed")

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "Invalid request body"}), 400

    allowed_keys = {"current_password", "username", "password"}
    if any(k not in allowed_keys for k in payload.keys()):
        return jsonify({"ok": False, "error": "Only current_password, username and password may be provided"}), 400

    current = payload.get("current_password", "")
    raw_user = payload.get("username", None)
    raw_pass = payload.get("password", None)

    if not isinstance(current, str):
        return jsonify({"ok": False, "error": "current_password must be a string"}), 400
    if raw_user is not None and not isinstance(raw_user, str):
        return jsonify({"ok": False, "error": "username must be a string"}), 400
    if raw_pass is not None and not isinstance(raw_pass, str):
        return jsonify({"ok": False, "error": "password must be a string"}), 400

    change_username = raw_user is not None and raw_user.strip() != ""
    change_password = raw_pass is not None and raw_pass.strip() != ""
    if not change_username and not change_password:
        return jsonify({"ok": False, "error": "Provide a new username, a new password, or both."}), 400

    # Re-authenticate with the CURRENT password BEFORE validating or writing
    # anything. _verify_password rate-limits and records the attempt.
    if not _verify_password(current):
        try:
            limited = _auth_failure_rate_limit_response()
            if limited is not None:
                return limited
        except Exception:
            pass
        return jsonify({"ok": False, "error": "Current password is incorrect."}), 401

    new_username = None
    if change_username:
        new_username = raw_user.strip()
        # #759: reject every char str.splitlines() treats as a line break
        # (incl. U+0085/U+2028/U+2029) plus the other C0 controls, so the
        # value persisted here is read back verbatim via .splitlines()[0] and
        # can never be silently truncated (stored username == login-effective
        # username). Same rule as setup_first_run above.
        if len(new_username) > 64 or re.search(r"[\r\n\x00-\x1f\x85\u2028\u2029]", new_username):
            return jsonify({"ok": False, "error": "Invalid username format"}), 400

    hashed_password = None
    new_password = None
    if change_password:
        new_password = raw_pass.strip()
        unmet = _password_requirements_unmet(new_password)
        if unmet or not _browser_password_is_usable(new_password):
            msg = "Password does not meet requirements: " + ", ".join(unmet) if unmet else "Password is not usable"
            return jsonify({"ok": False, "error": msg, "unmet_requirements": unmet}), 400
        from werkzeug.security import generate_password_hash
        hashed_password = generate_password_hash(new_password)

    if change_password:
        # #759: advance the session epoch FIRST, before the new password takes
        # effect, so the revocation of every OTHER session is durable before
        # the credential changes. If the epoch cannot be advanced, abort with
        # NOTHING changed -- never rotate the password while other sessions
        # stay authorized (fail closed). This also revokes THIS session until
        # it is re-stamped on the success path below.
        if not _bump_session_epoch():
            return jsonify({"ok": False, "error": "Failed to update session state; password unchanged."}), 500
        if not _persist_file_atomically(_PERSISTED_BROWSER_PASSWORD_FILE, hashed_password):
            return jsonify({"ok": False, "error": "Failed to persist new password to storage"}), 500
        # A non-blank BEETS_WEB_PASSWORD already in this process environment
        # wins over the persisted .browser_password hash (see
        # _security_auth_password priority + app_runtime boot-env note), so
        # clear it in-process -- otherwise the newly stored hash is silently
        # shadowed and the change would be a no-op. Mirrors the env-editor
        # save path, which blanks BEETS_WEB_PASSWORD for the same reason.
        os.environ["BEETS_WEB_PASSWORD"] = ""
    if change_username:
        if not _persist_file_atomically(_PERSISTED_BROWSER_USERNAME_FILE, new_username):
            return jsonify({"ok": False, "error": "Failed to persist new username to storage"}), 500

    try:
        _cleanup_initial_browser_password_if_replaced()
    except Exception:
        pass

    # Honesty check: confirm the new password is actually the effective one
    # now. If an external BEETS_WEB_PASSWORD_FILE (or similar) still shadows
    # the stored hash, report that instead of a false success.
    if change_password and not _check_password_value(new_password):
        return jsonify({
            "ok": False,
            "error": "The new password was saved but is being overridden by an external "
                     "BEETS_WEB_PASSWORD configuration. Remove it to manage credentials in the app.",
        }), 409

    # #759: re-stamp THIS session to the (now current) epoch so the actor who
    # just rotated the password stays signed in, while every OTHER session
    # carries the pre-rotation epoch and must re-authenticate. A password
    # change already advanced the epoch above (before the hash was written);
    # a username-only change left it unchanged, so this stamp is a no-op for
    # that case and session invalidation stays scoped to the password change.
    try:
        if change_username:
            session["user"] = new_username
        _stamp_session_epoch()
    except Exception:
        pass

    try:
        _invalidate_setup_status_cache()
    except Exception:
        pass

    return jsonify({
        "ok": True,
        "message": "Account credentials updated.",
        "username": new_username if change_username else _security_auth_username(),
        "username_changed": change_username,
        "password_changed": change_password,
    })


@app.post("/api/setup/test/beets")
def setup_test_beets():
    """Live connectivity test against Stock Beets Web & Integration plugin.

    Fail-closed architecture: the primary "stock Beets read test"
    (`ok`/`status` at the top level of this response) tests ONLY stock
    Beets' native Web API on :8337 (`beets_adapter.get_stats()`). The
    WebManager integration plugin handshake (`/webmanager/status`) is
    tested independently and reported in its own sub-object, never folded
    into the primary `ok` value.
    """
    csrf_failure = _setup_csrf_failure()
    if csrf_failure is not None:
        return csrf_failure

    from backend.beets_adapter import beets_adapter

    # 1. PRIMARY: stock Beets native Web REST API on :8337 (/stats). This
    #    alone determines the top-level ok/status/error fields. Nothing
    #    else -- not the plugin handshake, not the legacy agent -- can make
    #    this pass if stock Beets itself is unreachable.
    stock_ok = False
    stock_version = "stock"
    stock_error: Optional[str] = None
    try:
        stats = beets_adapter.get_stats()
        stock_ok = isinstance(stats, dict) and "items" in stats
        if not stock_ok:
            stock_error = "Beets returned an unexpected response."
    except Exception as ex:
        app.logger.warning("setup_test_beets: stock Beets read test failed: %s", ex)
        stock_error = "Beets inside Web Manager is unavailable. See the beets codes in /api/health."

    # 2. Integration plugin handshake, tested independently of #1's result.
    plugin_result: Dict[str, Any] = {"ok": False}
    try:
        plugin_status = beets_adapter.get_plugin_status()
        if isinstance(plugin_status, dict) and plugin_status.get("protocol_version"):
            plugin_version = str(plugin_status.get("beets_version") or "unknown")
            plugin_result = {
                "ok": True,
                "beets_version": plugin_version,
                "plugin_version": plugin_status.get("plugin_version", "1.0.0"),
                "protocol_version": plugin_status.get("protocol_version", "1.0"),
                "library_ready": plugin_status.get("library_ready", True),
            }
            if stock_ok:
                stock_version = plugin_version
        else:
            plugin_result = {"ok": False, "error": "WebManager plugin handshake returned an unexpected response."}
    except Exception as ex:
        app.logger.warning("setup_test_beets: integration plugin handshake failed: %s", ex)
        plugin_result = {"ok": False, "error": "WebManager integration plugin is unreachable or not authenticated."}

    if stock_ok:
        return jsonify({
            "ok": True,
            "status": "connected",
            "version": stock_version,
            "beets_version": stock_version,
            "message": "Beets is running inside Web Manager",
            "plugin_status": plugin_result,
        })

    return jsonify({
        "ok": False,
        "status": "failed",
        "error": stock_error or "Beets inside Web Manager is unavailable. See the beets codes in /api/health.",
        "plugin_status": plugin_result,
    }), 200


@app.post("/api/setup/complete")
def setup_mark_complete():
    """Mark first-run setup as done. Validates Beets connectivity and establishes session."""
    stub_mode = getattr(sys.modules.get("app"), "__routes_setup_test_stub__", False)
    try:
        from app import (
            _browser_password_is_usable,
            _security_auth_password,
            _security_auth_username,
            _set_browser_setup_state,
            _stamp_session_epoch,
        )
    except ImportError:
        if not stub_mode:
            raise

        def _browser_password_is_usable(value: str) -> bool:
            return True

        def _security_auth_password() -> str:
            return "stub-browser-password"

        def _security_auth_username() -> str:
            return "admin"

        def _set_browser_setup_state(state: str) -> bool:
            return True

        def _stamp_session_epoch() -> None:
            return None

    with _FIRST_RUN_LOCK:
        if _SETUP_COMPLETE_MARKER.exists():
            return jsonify({"ok": False, "error": "Setup already completed"}), 409

        beets_config_path, config_path_error = _checked_beets_config_path()
        diagnostics = _beets_plugin_diagnostics(beets_config_path)
        is_test_env = app.config.get("TESTING") or stub_mode or os.environ.get("BEETS_SKIP_ENGINE_CHECK", "").strip().lower() in ("1", "true", "yes", "on")
        if not diagnostics.get("remote_reachable") and not is_test_env:
            return jsonify({
                "ok": False,
                "error": "Cannot complete setup: Beets engine control agent is unreachable. Check Docker service and configuration."
            }), 400

        # Required Beets plugins must be healthy before completing setup, except
        # musicbrainz: its in-app fix (System -> Enable MusicBrainz) exists only
        # once setup is done, so blocking on it dead-ended the wizard (QA N5).
        # Setup completes with a warning; health keeps `musicbrainz_not_loaded`.
        completion_warnings: List[Dict[str, str]] = []
        if not is_test_env:
            if config_path_error:  # SEC-237-3
                return jsonify({"ok": False, "error": config_path_error}), 409
            try:
                from backend.beets_plugins import verify_all_plugins
                # The BEETS_CONFIG file itself, not a config.yaml beside it (#892 review 3).
                plugins_check = verify_all_plugins(beets_config_path.parent, config_file=beets_config_path)
            except Exception as exc:
                # Fail closed (#892 review 6): never complete setup unchecked. The
                # wizard's Finish resumes here, so a retry is enough.
                app.logger.warning("Plugin verification during setup_mark_complete failed: %s", type(exc).__name__)
                return jsonify({"ok": False, "error": "Beets plugin health could not be checked, so setup was "
                                "not completed; try again. If it keeps failing, see the server log."}), 503
            if not plugins_check.get("all_required_healthy", True):
                unhealthy = [
                    p["name"] for p in plugins_check.get("plugins", [])
                    if p.get("category") == "REQUIRED" and not p.get("healthy")
                ]
                if "musicbrainz" in unhealthy:
                    unhealthy.remove("musicbrainz")
                    mb = next((p for p in plugins_check.get("plugins", []) if p.get("name") == "musicbrainz"), {})
                    completion_warnings.append({
                        "id": "musicbrainz_not_loaded", "severity": "warning",
                        "message": _musicbrainz_setup_warning(mb.get("cause"), mb.get("note")),
                    })
                if unhealthy:
                    return jsonify({
                        "ok": False,
                        "error": f"Cannot complete setup: required Beets plugins are not yet healthy ({', '.join(unhealthy)}). Fix them as the plugin notes say, then restart Web Manager.",
                        "unhealthy_plugins": unhealthy,
                    }), 400

        if not _browser_password_is_usable(_security_auth_password()):
            return jsonify({"ok": False, "error": "Cannot complete setup: administrator credentials are not configured."}), 409

        if not _set_browser_setup_state("claimed"):
            return jsonify({"ok": False, "error": "Could not persist browser setup state."}), 500

        if not _claim_setup_completion_marker():
            # Either a concurrent/prior call already completed setup, or a
            # durable-storage failure occurred. Either way, do not report
            # success -- the caller must not be told setup finished twice.
            return jsonify({"ok": False, "error": "Setup already completed"}), 409

        try:
            session.clear()
            session.permanent = True
            session["authenticated"] = True
            session["user"] = _security_auth_username()
            _stamp_session_epoch()  # #759: bind this session to the current epoch
        except RuntimeError:
            if not stub_mode:
                raise

        if not is_test_env:
            completion_warnings.extend(_library_path_warning(scan=True))
        _invalidate_setup_status_cache()
        return jsonify({"ok": True, "message": "Setup completed successfully.", "warnings": completion_warnings})


@app.get("/health/live")
def health_live():
    """Liveness probe: the process is up and answering HTTP. No dependency
    checks — a failing DB/path should not make Docker/k8s kill the container
    (that's what readiness is for)."""
    return jsonify({"status": "alive", "version": _APP_VERSION, "revision": _APP_REVISION})


@app.get("/health/ready")
def health_ready():
    """Readiness probe: the embedded Beets engine answers over the plugin
    handshake plus this container's own mounts (checked locally,
    independent of Beets). A fresh install with no config.yaml is ready --
    Beets runs on its defaults and creates an empty library (reported as a
    warning by /api/health, not a readiness blocker)."""
    config_path, config_path_error = _checked_beets_config_path()
    diagnostics = _beets_plugin_diagnostics(config_path)
    paths = diagnostics.get("paths") if isinstance(diagnostics.get("paths"), dict) and diagnostics.get("paths") else _local_paths_report(config_path)

    blocking = []
    reachable = bool(diagnostics.get("remote_reachable"))
    if not reachable:
        blocking.append("Beets engine unavailable")
    if not (paths.get("config") or {}).get("writable"):
        blocking.append("config path not writable")
    if not (paths.get("downloads") or {}).get("writable"):
        blocking.append("downloads path not writable")
    # A missing config.yaml is NOT a blocker: the embedded engine falls back
    # to Beets' defaults (library beside config, MUSIC_ROOT as directory).
    # Only a config path that is refused outright (outside BEETSDIR, etc.)
    # blocks readiness.
    if config_path_error:
        blocking.append("beets config path invalid")
    # Required-plugin health comes from the effective runtime (the handshake's
    # loaded_plugins against the mandatory overlay), so this blocks a
    # genuinely failed required plugin with or without an on-disk config.
    if reachable and not diagnostics.get("plugin_loader_ok"):
        blocking.append("beets plugin loader failed")

    status = "ready" if not blocking else "warning"
    return jsonify({
        "status": status,
        "version": _APP_VERSION,
        "blocking_reasons": blocking,
        "beets": {
            "available": bool(diagnostics.get("available")),
            "remote_reachable": reachable,
            "version": diagnostics.get("version") or "",
            "plugin_loader_ok": bool(diagnostics.get("plugin_loader_ok")),
        },
    }), (200 if not blocking else 503)


@app.get("/health")
def health_root():
    """Alias for /api/health under the unprefixed convention most container
    orchestrators probe by default."""
    return health_live()


@app.get("/api/plugins/status")
@app.get("/api/setup/plugins")
def plugins_status():
    """Return comprehensive Beets plugin verification report across categories."""
    beets_config_path, config_path_error = _checked_beets_config_path()
    if config_path_error:
        return jsonify({"ok": False, "all_required_healthy": False, "error": config_path_error}), 409
    try:
        from backend.beets_plugins import verify_all_plugins
        report = verify_all_plugins(beets_config_path.parent, config_file=beets_config_path)
    except Exception as exc:
        app.logger.error("plugins_status failed: %s", type(exc).__name__)  # #892 G7
        report = {
            "ok": False,
            "all_required_healthy": False,
            "verification_failed": True,
            "required_count": 0,
            "required_healthy_count": 0,
            "plugins": [],
            "recommended_missing": [],
            "categories": {"required": [], "recommended": [], "optional": [], "integration": []},
            "summary": {"total": 0, "healthy": 0, "errors": ["Beets plugin verification failed."]},
        }
    return jsonify(_redact_plugins_report(report))


@app.post("/api/plugins/verify")
@app.post("/api/setup/plugins/verify")
def plugins_verify():
    """Re-run plugin verification without mutating any configuration files."""
    csrf_failure = _setup_csrf_failure()
    if csrf_failure is not None:
        return csrf_failure
    beets_config_path, config_path_error = _checked_beets_config_path()
    if config_path_error:
        return jsonify({"ok": False, "all_required_healthy": False, "error": config_path_error}), 409
    try:
        from backend.beets_plugins import verify_all_plugins
        result = verify_all_plugins(beets_config_path.parent, config_file=beets_config_path)
    except Exception as exc:
        app.logger.error("plugins_verify failed: %s", type(exc).__name__)  # #892 G7
        return jsonify({
            "ok": False,
            "all_required_healthy": False,
            "verification_failed": True,
            "error": "Beets plugin verification failed.",
        }), 500
    return jsonify(_redact_plugins_report(result))


# ── Opt-in Beets config edits (BI-5 / BI-6) ──────────────────────────────────
# These are the ONLY setup routes that edit an existing Beets config.yaml.
# Each one is an explicit user action (POST + CSRF), writes a timestamped
# backup before touching the file, writes atomically, never changes a key it
# was not asked to change, and reports restart_required because stock Beets
# reads config.yaml only at startup.


_BEETS_CONFIG_PREVIEW_STALE = "config.yaml changed since the preview; review the change again before applying it."
_BEETS_CONFIG_EDIT_REFUSED = (
    "config.yaml cannot be edited safely (missing, unreadable, or an unsupported "
    "layout such as an inline `web:` mapping); edit it manually. Details are in the server log."
)


_BEETS_CONFIG_EMBEDDED_REFUSED = (
    "Beets runs inside Web Manager, so this change to config.yaml is refused from the browser "
    "(see Embedded Beets in docs/CONFIGURATION.md). Edit config.yaml on the server and restart Web Manager."
)


def _beets_config_edit_error(exc: Exception, operation: str):
    from backend.beets_plugins import BeetsConfigEditError
    from backend.config_manager import (CONFIG_PATH_ERROR_MESSAGE, ConfigCodeExecutionEditRefused, ConfigConflictError,
                                        ConfigError, ConfigPathError)
    if isinstance(exc, ConfigCodeExecutionEditRefused):
        # Embedded engine: the planned edit is outside the browser allowlist
        # (403). Fixed text, as below; the refused keys are in the server log.
        app.logger.warning("%s refused: %s", operation, exc)
        return jsonify({"ok": False, "error": _BEETS_CONFIG_EMBEDDED_REFUSED, "code": exc.error_code}), exc.status_code
    if isinstance(exc, ConfigPathError):
        # Path-policy refusal (BEETS_CONFIG outside BEETSDIR); fixed text.
        return jsonify({"ok": False, "error": CONFIG_PATH_ERROR_MESSAGE}), exc.status_code
    if isinstance(exc, ConfigConflictError):
        # QA N7: config.yaml changed after the preview; nothing was written.
        return jsonify({"ok": False, "error": _BEETS_CONFIG_PREVIEW_STALE, "code": "config_revision_conflict"}), 409
    if isinstance(exc, ConfigError):
        return jsonify({"ok": False, "error": "Beets config update failed."}), exc.status_code
    if isinstance(exc, ValueError):
        return jsonify({"ok": False, "error": "Unsupported plugin selection."}), 400
    if isinstance(exc, BeetsConfigEditError):
        # CodeQL #1371: fixed text only; the specific reason (inline `web:`
        # mapping, missing or unreadable file) is logged server-side.
        app.logger.warning("%s refused: %s", operation, exc)
        return jsonify({"ok": False, "error": _BEETS_CONFIG_EDIT_REFUSED}), 409
    app.logger.error("%s failed: %s", operation, exc, exc_info=True)
    return jsonify({"ok": False, "error": "Beets config update failed."}), 500


# Literal path (not the constant) so the AST endpoint inventory sees it.


@app.get("/api/setup/plugins/recommended")
def setup_plugins_recommended_preview():
    """Read-only preview (unified diff) of enabling the recommended plugins."""
    try:
        from backend.beets_plugins import preview_recommended_plugins
        from backend.config_manager import get_config_path
        beets_config_path = get_config_path()
        # ?plugins=a,b previews exactly what apply writes for that list;
        # an unknown or refused name is a ValueError -> 400.
        selection = request.args.get("plugins")
        result = preview_recommended_plugins(
            beets_config_path, None if selection is None else [p for p in selection.split(",") if p.strip()]
        )
    except Exception as exc:
        return _beets_config_edit_error(exc, "setup_plugins_recommended_preview")
    return jsonify(result)


@app.post("/api/setup/plugins/recommended/apply")
def setup_plugins_recommended_apply():
    """Explicit opt-in: add the selected recommended plugins to config.yaml.

    Body: {"plugins": ["fetchart", ...], "revision": "<preview revision>"} --
    every name must come from the recommended list returned by the preview
    route, and ``revision`` is the preview's: a file changed since is a 409
    and nothing is written (QA N7), as for the config editor.
    """
    csrf_failure = _setup_csrf_failure()
    if csrf_failure is not None:
        return csrf_failure
    body = request.get_json(silent=True)
    plugins = body.get("plugins") if isinstance(body, dict) else None
    if not isinstance(plugins, list) or not all(isinstance(p, str) for p in plugins):
        return jsonify({"ok": False, "error": "Body must be {\"plugins\": [names]}."}), 400
    revision = body.get("revision")
    try:
        from backend.beets_plugins import apply_recommended_plugins
        from backend.config_manager import get_config_path
        beets_config_path = get_config_path()
        if not isinstance(revision, str) or not revision:
            return jsonify({"ok": False, "error": "revision from the preview is required",
                            "code": "config_missing_revision"}), 428
        result = apply_recommended_plugins(beets_config_path, plugins, expected_revision=revision)
    except Exception as exc:
        return _beets_config_edit_error(exc, "setup_plugins_recommended_apply")
    _invalidate_setup_status_cache()
    return jsonify(result)

