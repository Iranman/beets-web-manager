"""Album and artist artwork: fetch, validate, cache and repair (ARCH-001).
"""

from __future__ import annotations
from backend import config_layers
from backend.build_info import build_info
from backend.json_state import atomic_write_json, load_json_object

import backend.provider_boundary as provider_boundary
import base64, hashlib, html, io, json, os, re, threading, time, unicodedata
import urllib.error
from backend.security import OutboundPolicyError, resolve_public_target
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from backend.app_runtime import _app_logger, ARTIST_IMAGE_CACHE_DIR, ART_REPAIR_LAST_FILE, METADATA_CACHE_ROOT, MUSIC_ROOT, RELEASE_ART_CACHE_DIR, _s, _up, _ur
from backend.app_runtime import _path_has_symlink_component_under, _path_is_under, _redact_security_text, _split_collab_credit
from backend.beets_adapter import lib, BeetsError, BeetsUnavailableError
from backend.config_manager import get_config_path
import backend.composite_workflows as composite_workflows
from backend.transaction_engine import _sniff_unsupported_image_format

# ── ARCH-001 extracted code ──


def _beets_config_discogs_token() -> str:
    try:
        # BEETSDIR containment, like every other config.yaml reader: a
        # BEETS_CONFIG pointing elsewhere is never read (#239 / #183).
        cfg_path = get_config_path()
        in_discogs = False
        discogs_indent = 0
        for raw in cfg_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = len(raw) - len(raw.lstrip(" "))
            if indent == 0 and stripped.endswith(":"):
                in_discogs = stripped[:-1].strip() == "discogs"
                discogs_indent = indent
                continue
            if in_discogs and indent <= discogs_indent:
                in_discogs = False
            if in_discogs and stripped.startswith("user_token:"):
                return stripped.split(":", 1)[1].strip().strip("\"'")
    except Exception:
        pass
    return ""


DISCOGS_TOKEN = (
    config_layers.legacy_env_value("DISCOGS_TOKEN").strip()
    or _beets_config_discogs_token()
)


def _artist_name_key(s: str) -> str:
    return re.sub(r'[^a-z0-9]', '', (s or "").lower().replace("&", "and"))


# Image URLs come from users or provider responses, so they are fetched with
# provider_boundary.opened_public(): public internet only, the outbound
# allowlist ignored, the socket pinned to the validated address, and every
# redirect hop re-validated (CodeQL #1350).
_IMAGE_FETCH_HEADERS = {"User-Agent": "BeetsWebControl/1.0"}


# ── Verified artist photos (MBID-linked only) ────────────────────────────────
# An artist photo is resolved ONLY from the artist's MusicBrainz Artist MBID:
#   1. MB artist url-rels -> the Wikidata item -> its image (P18) on Wikimedia
#      Commons, kept only under a free licence (public domain, CC0, CC BY,
#      CC BY-SA), with licence and attribution stored;
#   2. MB artist url-rels -> the linked Discogs artist ID -> /artists/{id}
#      images (only when DISCOGS_TOKEN is configured).
# There is no name search anywhere: no verified link means no photo, and the
# UI shows its placeholder. The cache is keyed by MBID under
# ARTIST_IMAGE_CACHE_DIR/verified/; the old name-keyed files one level up
# (from the retired Discogs name search) are left on disk and served only until
# the backfill switch-over (see artist_photo_verified_only).
# Photos are presentation-only: never written into music files, tags, Plex
# or MusicBrainz.

_ARTIST_IMAGE_MAX_BYTES = 8 * 1024 * 1024
_ARTIST_PHOTO_JSON_MAX_BYTES = 2 * 1024 * 1024
_ARTIST_PHOTO_MISS_TTL = 7 * 24 * 3600   # verified "no photo": re-check weekly
_ARTIST_PHOTO_RETRY_TTL = 3600           # provider down / rate limited: retry in an hour
# Minimum seconds between requests per host. MusicBrainz asks for <= 1/s;
# Wikimedia allows a client without a contact User-Agent 10 requests/minute
# (https://www.mediawiki.org/wiki/Wikimedia_APIs/Rate_limits).
_ARTIST_PHOTO_INTERVALS = {"musicbrainz.org": 1.1, "www.wikidata.org": 6.5,
                           "commons.wikimedia.org": 6.5, "upload.wikimedia.org": 6.5}
_ARTIST_PHOTO_UA = {"User-Agent": "BeetsWebControl/1.0 (beets-webcontrol)"}
_WIKIMEDIA_HOSTS = frozenset({"www.wikidata.org", "commons.wikimedia.org", "upload.wikimedia.org"})
# WIKIMEDIA_CONTACT: optional operator contact (URL or email) sent to Wikimedia
# only. Printable ASCII, no "(" or ")", at most 200 characters; anything else
# is ignored, so the value can never add a header or break the UA syntax.
_WIKIMEDIA_CONTACT_RE = re.compile(r"\A[\x20-\x27\x2a-\x7e]{1,200}\Z")
_WIKIMEDIA_CONTACT_INTERVAL = 0.5        # identified clients get ~200 requests/minute
_wikimedia_contact_warned = [False]


def _wikimedia_contact() -> str:
    """The validated WIKIMEDIA_CONTACT, read live (no restart), or ""."""
    raw = config_layers.legacy_env_value("WIKIMEDIA_CONTACT").strip()
    if raw and not _WIKIMEDIA_CONTACT_RE.match(raw):
        if not _wikimedia_contact_warned[0]:
            _wikimedia_contact_warned[0] = True
            _app_logger.warning("WIKIMEDIA_CONTACT is ignored: use at most 200 printable characters, "
                                "without parentheses or line breaks")
        return ""
    return raw


def _wikimedia_user_agent() -> str:
    """One User-Agent for every Wikimedia host (Wikidata, Commons, upload)."""
    base = f"BeetsWebControl/{build_info().get('version') or 'unknown'}"
    contact = _wikimedia_contact()
    return f"{base} ({contact})" if contact else base
_ARTIST_PHOTO_MIME = {".jpg": "image/jpeg", ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp"}
# ponytail: one global lock serialises photo lookups (and spaces MB calls);
# per-MBID locks if cold-library resolution ever needs to be faster.
_artist_photo_lock = threading.Lock()
_artist_photo_last: Dict[str, float] = {}
_ARTIST_MBID_RE = re.compile(r"\A[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
_ARTIST_FOLDER_STAMP_RE = re.compile(
    r"[({]([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})[)}]\s*\Z")
_WIKIDATA_REL_RE = re.compile(r"\Ahttps?://(?:www\.)?wikidata\.org/wiki/(Q[1-9][0-9]{0,11})/?\Z")
_DISCOGS_REL_RE = re.compile(r"\Ahttps?://(?:www\.)?discogs\.com/artist/([1-9][0-9]{0,11})(?:-[^/?#]*)?/?\Z")
# Commons licence identifiers (extmetadata License / LicenseShortName) we accept.
_FREE_LICENSE_RE = re.compile(
    r"\A(?:pd|public domain|cc0|cc-zero|cc0 1\.0|cc[- ]by(?:[- ]sa)?(?:[- ]\d+(?:\.\d+)?)?(?:[- ][a-z]{2,3})?)\Z")
_NON_FREE_LICENSE_RE = re.compile(r"(?:\bnc\b|\bnd\b|non-?commercial|no-?deriv|fair use|non-?free)")


# MusicBrainz special purpose artists: placeholders, never a person or group
# with a photo (https://musicbrainz.org/doc/Style/Unknown_and_untitled/Special_purpose_artist).
_SPECIAL_PURPOSE_ARTIST_MBIDS = frozenset({
    "89ad4ac3-39f7-470e-963a-56509c546377",  # Various Artists
    "125ec42a-7229-4250-afc5-e057484327fe",  # [unknown]
    "eec63d3c-3b81-4ad4-b1e4-7c147d4d2b61",  # [no artist]
    "f731ccc4-e22a-43af-a747-64213329e088",  # [anonymous]
    "9be7f096-97ec-4615-8957-8d40b5dcbc41",  # [traditional]
    "314e1c25-dde7-4e4d-b2f4-0a7b9f7c56dc",  # [dialogue]
    "33cf029c-63b0-41a0-9855-be2a3665fb3b",  # [data]
    "66ea0139-149f-4a0c-8fbf-5ea9ec4a6e49",  # [Disney]
    "a0ef7e1d-44ff-4039-9435-7d5fefdeecc9",  # [theatre]
    "80a8851f-444c-4539-892b-ad2a49292aa9",  # [language instruction]
    "0fdbe3c6-7700-4a31-ae54-b53f06ae1cfa",
    "1220c6aa-41a5-47b4-99e1-9dd586e491cc",
    "90068d37-bae7-4292-be4a-704c145bd616",
    "7e84f845-ac16-41fe-9ff8-df12eb32af55",  # MusicBrainz Test Artist
})


def _norm_mbid(value: Any) -> str:
    """A lower-case Artist MBID, or "" (malformed, or a special purpose artist)."""
    mbid = _s(value).strip().lower()
    return mbid if _ARTIST_MBID_RE.match(mbid) and mbid not in _SPECIAL_PURPOSE_ARTIST_MBIDS else ""


def _artist_card_key(name: Any) -> str:
    """Exact-name key for mapping a Library card to Beets' album artist: folder
    stamp stripped, NFKC, casefolded, whitespace collapsed. No characters are
    dropped, so "ДДТ" and "Кино", or "MIA" and "M.I.A.", never share a key."""
    text = _ARTIST_FOLDER_STAMP_RE.sub("", _s(name))
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _host_in(*hosts: str):
    allowed = frozenset(hosts)

    def ok(url: str) -> bool:
        parsed = _up.urlparse(url or "")
        try:
            port = parsed.port
        except ValueError:
            return False
        return (parsed.scheme == "https" and (parsed.hostname or "").lower() in allowed
                and not parsed.username and not parsed.password and port in (None, 443))
    return ok


def _artist_image_cache_file(name: str) -> Path:
    """``name`` confined to the verified artist-photo dir (realpath containment)."""
    root = os.path.realpath(str(ARTIST_IMAGE_CACHE_DIR / "verified"))
    path = os.path.realpath(os.path.join(root, name))
    if not path.startswith(root + os.sep) or os.path.dirname(path) != root:
        raise ValueError("artist photo cache path escapes the cache dir")
    return Path(path)


def _artist_photo_meta(mbid: str) -> Dict[str, Any]:
    mbid = _norm_mbid(mbid)
    if not mbid:
        return {}
    try:
        meta = json.loads(_artist_image_cache_file(f"{mbid}.json").read_text(encoding="utf-8"))
        return meta if isinstance(meta, dict) else {}
    except Exception:
        return {}


def _verified_artist_photo_file(mbid: str) -> Tuple[str, str]:
    """(path, mime) of a cached verified photo, or ("", "")."""
    meta = _artist_photo_meta(mbid)
    image_name = _s(meta.get("image_file", "") or "")
    ext = Path(image_name).suffix.lower()
    if meta.get("miss") or image_name != f"{_norm_mbid(mbid)}{ext}" or ext not in _ARTIST_PHOTO_MIME:
        return "", ""
    try:
        path = _artist_image_cache_file(image_name)
    except ValueError:
        return "", ""
    return (str(path), _ARTIST_PHOTO_MIME[ext]) if path.is_file() else ("", "")


def _verified_artist_photo_info(mbid: str) -> Dict[str, Any]:
    """The API view of a cached verified photo: {url, source, license, ...} or {}."""
    path, _mime = _verified_artist_photo_file(mbid)
    if not path:
        return {}
    meta = _artist_photo_meta(mbid)
    return {
        "url": f"/api/artist-image-cache/{_norm_mbid(mbid)}?v={int(os.path.getmtime(path))}",
        "source": _s(meta.get("source", "")),
        "license": _s(meta.get("license", "")),
        "license_url": _s(meta.get("license_url", "")),
        "attribution": _s(meta.get("attribution", "")),
        "source_url": _s(meta.get("source_url", "")),
    }


def _artist_photo_miss_fresh(mbid: str) -> bool:
    meta = _artist_photo_meta(mbid)
    if not meta.get("miss"):
        return False
    ttl = _ARTIST_PHOTO_RETRY_TTL if meta.get("transient") else _ARTIST_PHOTO_MISS_TTL
    try:
        return time.time() - float(meta.get("checked_at") or 0) < ttl
    except (TypeError, ValueError):
        return False


def _artist_image_cache_write_meta(mbid: str, meta: Dict[str, Any]) -> None:
    tmp = _artist_image_cache_file(f"{mbid}.json.tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(_artist_image_cache_file(f"{mbid}.json"))


def _artist_photo_transient(exc: BaseException) -> bool:
    """True when the provider could not be asked (down, timeout, 401/403, 429,
    5xx, malformed reply); False when it answered by refusing this request
    (a 4xx) or the outbound policy refused the URL (bad data)."""
    if isinstance(exc, OutboundPolicyError):
        # DNS/connect failure wrapped by the policy (security._resolve_host) is
        # an outage; a refused address, host or redirect is a definitive answer.
        return provider_boundary.unresolved_host(exc)
    err = provider_boundary.classify_exception(exc)
    return not (err.outcome == provider_boundary.ProviderOutcome.REJECTED and err.status_code is not None)


def _artist_photo_throttle(host: str) -> None:
    """Space requests to ``host`` (called under _artist_photo_lock)."""
    interval = _ARTIST_PHOTO_INTERVALS.get(host, 0)
    if host in _WIKIMEDIA_HOSTS and _wikimedia_contact():
        interval = min(interval, _WIKIMEDIA_CONTACT_INTERVAL)
    wait = interval - (time.monotonic() - _artist_photo_last.get(host, -1e9))
    if wait > 0:
        time.sleep(wait)
    _artist_photo_last[host] = time.monotonic()


def _artist_photo_json(provider: str, url: str, host: str, headers: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    _artist_photo_throttle(host)
    ua = {"User-Agent": _wikimedia_user_agent()} if host in _WIKIMEDIA_HOSTS else _ARTIST_PHOTO_UA
    kw = dict(timeout=10, headers={**ua, **(headers or {})},
              max_bytes=_ARTIST_PHOTO_JSON_MAX_BYTES, allow_url=_host_in(host))
    # Provider names stay literal at the call (tests/test_provider_boundary_opened.py).
    if provider == "musicbrainz":
        opened = provider_boundary.opened_public("musicbrainz", url, **kw)
    elif provider == "discogs":
        opened = provider_boundary.opened_public("discogs", url, **kw)
    else:
        opened = provider_boundary.opened_public("wikimedia", url, **kw)
    with opened as r:
        data = json.loads(r.read(_ARTIST_PHOTO_JSON_MAX_BYTES))
    if not isinstance(data, dict):
        raise ValueError("malformed provider response")
    return data


def _mb_artist_photo_links(mbid: str) -> Dict[str, str]:
    """{"wikidata": "Q..", "discogs": "123"} from the MB artist's url-rels.
    A source linked more than once with different targets is ambiguous and dropped."""
    data = _artist_photo_json("musicbrainz", f"https://musicbrainz.org/ws/2/artist/{mbid}?inc=url-rels&fmt=json",
                              "musicbrainz.org")
    found: Dict[str, set] = {"wikidata": set(), "discogs": set()}
    for rel in data.get("relations") or []:
        if not isinstance(rel, dict) or rel.get("ended") or rel.get("type") not in found:
            continue
        resource = _s((rel.get("url") or {}).get("resource") if isinstance(rel.get("url"), dict) else "")
        m = (_WIKIDATA_REL_RE if rel["type"] == "wikidata" else _DISCOGS_REL_RE).match(resource.strip())
        if m:
            found[rel["type"]].add(m.group(1))
    return {k: next(iter(v)) for k, v in found.items() if len(v) == 1}


def _commons_text(meta: Dict[str, Any], key: str) -> str:
    value = (meta.get(key) or {}).get("value") if isinstance(meta.get(key), dict) else ""
    text = html.unescape(re.sub(r"<[^>]*>", " ", _s(value)))
    return re.sub(r"\s+", " ", text).strip()[:300]


def _commons_free_license(meta: Dict[str, Any]) -> str:
    """The licence short name when the Commons file is freely licensed, else ""."""
    if _commons_text(meta, "NonFree").lower() in {"true", "1", "yes"}:
        return ""
    names = [_commons_text(meta, k).lower() for k in ("License", "LicenseShortName")]
    names = [n for n in names if n]
    if not names or any(_NON_FREE_LICENSE_RE.search(n) for n in names):
        return ""
    if not any(_FREE_LICENSE_RE.match(n) for n in names):
        return ""
    return _commons_text(meta, "LicenseShortName") or _commons_text(meta, "License")


def _wikimedia_artist_photo(qid: str) -> Dict[str, str]:
    """The Wikidata item's P18 image on Commons, if freely licensed; {} otherwise."""
    claims_url = "https://www.wikidata.org/w/api.php?" + _up.urlencode(
        {"action": "wbgetclaims", "entity": qid, "property": "P18", "format": "json"})
    claims = ((_artist_photo_json("wikimedia", claims_url, "www.wikidata.org").get("claims") or {}).get("P18") or [])
    files = []
    for claim in sorted((c for c in claims if isinstance(c, dict)), key=lambda c: c.get("rank") != "preferred"):
        snak = claim.get("mainsnak") or {}
        value = ((snak.get("datavalue") or {}).get("value") if isinstance(snak, dict) else None)
        if claim.get("rank") != "deprecated" and isinstance(value, str) and value.strip():
            files.append(value.strip())
    if not files:
        return {}
    info_url = "https://commons.wikimedia.org/w/api.php?" + _up.urlencode({
        "action": "query", "prop": "imageinfo", "iiprop": "url|mime|extmetadata", "iiurlwidth": "640",
        "titles": f"File:{files[0]}", "format": "json", "formatversion": "2"})
    pages = (_artist_photo_json("wikimedia", info_url, "commons.wikimedia.org").get("query") or {}).get("pages") or []
    page = pages[0] if pages and isinstance(pages[0], dict) else {}
    info = (page.get("imageinfo") or [{}])[0]
    if not isinstance(info, dict):
        return {}
    meta = info.get("extmetadata") if isinstance(info.get("extmetadata"), dict) else {}
    license_name = _commons_free_license(meta)
    image_url = _s(info.get("thumburl") or info.get("url"))
    if not license_name or not _host_in("upload.wikimedia.org")(image_url):
        return {}
    page_url = _s(info.get("descriptionurl"))
    page_url = page_url if _host_in("commons.wikimedia.org")(page_url) else ""
    license_url = _commons_text(meta, "LicenseUrl")
    attribution = _commons_text(meta, "Artist") or _commons_text(meta, "Credit")
    if not attribution and re.match(r"cc[- ]by", license_name.lower()):
        if not page_url:
            return {}  # an attribution licence with nothing to credit: refused
        attribution = "See the Wikimedia Commons file page"
    return {
        "image_url": image_url,
        "source": "wikimedia",
        "license": license_name,
        "license_url": license_url if re.match(r"\Ahttps?://", license_url) else "",
        "attribution": attribution,
        "source_url": page_url,
    }


def _discogs_artist_photo(discogs_id: str) -> Dict[str, str]:
    """The MB-linked Discogs artist's primary image; {} without DISCOGS_TOKEN."""
    if not DISCOGS_TOKEN:
        return {}
    data = _artist_photo_json("discogs", f"https://api.discogs.com/artists/{discogs_id}", "api.discogs.com",
                              headers={"Authorization": f"Discogs token={DISCOGS_TOKEN}"})
    images = sorted((i for i in data.get("images") or [] if isinstance(i, dict)), key=lambda i: i.get("type") != "primary")
    image_url = _s(images[0].get("uri")) if images else ""
    if not _host_in("i.discogs.com")(image_url):
        return {}
    return {"image_url": image_url, "source": "discogs", "license": "", "license_url": "",
            "attribution": "Discogs", "source_url": f"https://www.discogs.com/artist/{discogs_id}"}


def _artist_image_cache_download(mbid: str, hit: Dict[str, str]) -> bool:
    """Download ``hit["image_url"]`` into the verified cache. False when the
    host answered without a usable image; raises when it could not be asked."""
    image_host = "upload.wikimedia.org" if hit.get("source") == "wikimedia" else "i.discogs.com"
    _artist_photo_throttle(image_host)
    headers = {"User-Agent": _wikimedia_user_agent()} if image_host in _WIKIMEDIA_HOSTS else _IMAGE_FETCH_HEADERS
    try:
        with provider_boundary.opened_public("artwork", hit["image_url"], timeout=15, headers=headers,
                                             max_bytes=_ARTIST_IMAGE_MAX_BYTES + 1,
                                             allow_url=_host_in(image_host)) as r:
            blob = r.read(_ARTIST_IMAGE_MAX_BYTES + 1)
    except Exception as exc:
        if _artist_photo_transient(exc):
            raise
        return False
    ext = _release_art_image_ext(blob or b"")
    if not ext or len(blob) > _ARTIST_IMAGE_MAX_BYTES:
        return False
    image_name = f"{mbid}{ext}"
    tmp = _artist_image_cache_file(f"{image_name}.tmp")
    tmp.write_bytes(blob)
    tmp.replace(_artist_image_cache_file(image_name))
    for other in _ARTIST_PHOTO_MIME:
        if other != ext:
            _artist_image_cache_file(f"{mbid}{other}").unlink(missing_ok=True)
    _artist_image_cache_write_meta(mbid, {
        "mbid": mbid, "image_file": image_name, "image_url": hit["image_url"], "cached_at": time.time(),
        **{k: _s(hit.get(k, "")) for k in ("source", "license", "license_url", "attribution", "source_url")},
    })
    return True


# After a provider answers 429, no artist-photo request is made until its
# Retry-After (default 60 s, at most 15 min) has passed, and nothing is cached
# for the artist that hit it, so the backfill retries it after the pause.
# ponytail: one cooldown for all photo hosts; per-host if one provider's limit
# should stop blocking the others.
_ARTIST_PHOTO_COOLDOWN_DEFAULT = 60.0
_ARTIST_PHOTO_COOLDOWN_MAX = 900.0
_artist_photo_cooldown_until = [0.0]


def _artist_photo_cooldown_left() -> float:
    return max(0.0, _artist_photo_cooldown_until[0] - time.monotonic())


def _artist_photo_note_rate_limit(exc: BaseException) -> bool:
    err = provider_boundary.classify_exception(exc)
    if err.outcome != provider_boundary.ProviderOutcome.RATE_LIMITED:
        return False
    pause = err.retry_after if err.retry_after is not None else _ARTIST_PHOTO_COOLDOWN_DEFAULT
    _artist_photo_cooldown_until[0] = time.monotonic() + min(_ARTIST_PHOTO_COOLDOWN_MAX, max(1.0, float(pause)))
    return True


def _fetch_verified_artist_photo(mbid: str, *, wait: float = 2) -> Dict[str, Any]:
    """Resolve, cache and return the verified photo for an Artist MBID ({} = none).

    Lazy and per artist: a cached photo or a fresh negative entry answers with
    no request; a miss is cached for a week, a provider failure for an hour,
    a rate limit not at all (see _artist_photo_note_rate_limit). ``wait`` is
    how long to wait for another lookup to finish (the backfill job waits)."""
    mbid = _norm_mbid(mbid)
    if not mbid:
        return {}
    cached = _verified_artist_photo_info(mbid)
    if cached or _artist_photo_miss_fresh(mbid) or _artist_photo_cooldown_left():
        return cached
    if not _artist_photo_lock.acquire(timeout=wait):
        return {}  # busy with another artist: not cached, the next view asks again
    try:
        cached = _verified_artist_photo_info(mbid)
        if cached or _artist_photo_miss_fresh(mbid) or _artist_photo_cooldown_left():
            return cached
        (ARTIST_IMAGE_CACHE_DIR / "verified").mkdir(parents=True, exist_ok=True)
        transient = limited = False
        try:
            links = _mb_artist_photo_links(mbid)
        except Exception as exc:
            links, transient = {}, _artist_photo_transient(exc)
            limited = _artist_photo_note_rate_limit(exc)
        for source, fetch in (("wikidata", _wikimedia_artist_photo), ("discogs", _discogs_artist_photo)):
            if source not in links or limited:
                continue
            try:
                hit = fetch(links[source])
                if hit and _artist_image_cache_download(mbid, hit):
                    return _verified_artist_photo_info(mbid)
            except Exception as exc:
                transient = transient or _artist_photo_transient(exc)
                limited = _artist_photo_note_rate_limit(exc)
                _app_logger.info("artist photo %s lookup failed for %s: %s", source, mbid,
                                 _redact_security_text(provider_boundary.classify_exception(exc)))
        if not limited:
            _artist_image_cache_write_meta(mbid, {"mbid": mbid, "miss": True, "transient": transient,
                                                  "checked_at": time.time()})
        return {}
    except Exception as exc:  # cache dir unwritable etc.: no photo, never a page error
        _app_logger.warning("artist photo lookup failed for %s: %s", mbid, _redact_security_text(exc))
        return {}
    finally:
        _artist_photo_lock.release()


_ANY_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _mbid_values(value: Any) -> List[str]:
    """Every UUID in a Beets multi-value MBID field: a list/tuple (Beets 2.14),
    a NUL/";"/","-joined string, or a stringified list from an older payload."""
    if isinstance(value, (list, tuple)):
        value = " ".join(_s(v) for v in value)
    return [m.lower() for m in _ANY_UUID_RE.findall(_s(value))]


# Legacy rows only (no mb_albumartistids): any of these reads as two or more
# artists. "Tyler, The Creator" / "Earth, Wind & Fire" in that state lose the
# photo too: withholding beats showing another artist's.
_FEAT_CREDIT_RE = re.compile(r"\s(?:feat\.?|ft\.?|featuring|vs\.?|/)\s|,\s", re.IGNORECASE)


def _album_is_collaboration(album: Dict[str, Any]) -> bool:
    """More than one Artist MBID, or (legacy rows with no mb_albumartistids)
    a credit that reads as two or more artists."""
    ids = set(_mbid_values(album.get("mb_albumartistids")))
    if ids:
        return len(ids) > 1
    credit = _s(album.get("albumartist") or album.get("artist"))
    return len(_split_collab_credit(credit)) > 1 or bool(_FEAT_CREDIT_RE.search(credit))


def _album_single_artist_mbid(album: Dict[str, Any]) -> str:
    """The album's own Artist MBID when it is credited to exactly one artist.
    A collaboration's mb_albumartistid is only its FIRST artist, so it never
    identifies the card; withholding beats showing another artist's photo."""
    if _album_is_collaboration(album):
        return ""
    return _norm_mbid(album.get("mb_albumartistid"))


def _artist_entry_mbid(artist: Dict[str, Any]) -> str:
    """A Library artist entry's verified Artist MBID, or "" when it has none
    or more than one (its own single-artist albums plus its folder stamp)."""
    own = [a for a in artist.get("albums") or [] if isinstance(a, dict) and not a.get("virtual_appearance")]
    ids = {_album_single_artist_mbid(a) for a in own}
    ids.discard("")
    if own and not ids and all(_album_is_collaboration(a) for a in own):
        # Beets stamps a collaboration's credit folder with its FIRST artist's
        # MBID ("A feat. B (A's MBID)"), so the stamp alone proves nothing here.
        return ""
    for text in (_s(artist.get("path")).replace("\\", "/").rstrip("/").rsplit("/", 1)[-1], _s(artist.get("name"))):
        stamp = _ARTIST_FOLDER_STAMP_RE.search(text)
        if stamp:
            ids.add(_norm_mbid(stamp.group(1)))
    ids.discard("")
    return next(iter(ids)) if len(ids) == 1 else ""


def _attach_artist_image_cache_urls(artists: List[Dict[str, Any]]) -> None:
    legacy = not artist_photo_verified_only()  # once per payload, not per artist
    for artist in artists:
        if not isinstance(artist, dict):
            continue
        mbid = _artist_entry_mbid(artist)
        info = _verified_artist_photo_info(mbid) if mbid else {}
        url = info.get("url", "") or (_legacy_artist_photo_url(_s(artist.get("name", "")), gated=True) if legacy else "")
        artist["mb_artistid"] = mbid
        artist["image_url"] = url
        artist["artist_image_url"] = url
        artist["image_source"] = info.get("source", "")
        artist["image_license"] = info.get("license", "")
        artist["image_attribution"] = info.get("attribution", "")
        artist["image_source_url"] = info.get("source_url", "")


# ── Switch-over from the retired name-matched cache ──────────────────────────
# Existing installs have name-keyed photos from the retired Discogs name search
# directly under ARTIST_IMAGE_CACHE_DIR. Until the artist-photo backfill job has
# resolved every Library Artist MBID once (photo or verified "no photo"), an
# artist with no verified photo keeps its old cached photo, so deploying does
# not blank the Library. After that (or with ARTIST_PHOTO_SERVE_VERIFIED_ONLY=
# true, or when there is no old cache, as on a new install) only verified
# photos are served. The old files are never deleted and never re-fetched.
_LEGACY_ARTIST_IMAGE_KEY_RE = re.compile(r"\A[a-z0-9][a-z0-9-]{0,120}-[0-9a-f]{12}\Z")
_LEGACY_ARTIST_IMAGE_MIME = {**_ARTIST_PHOTO_MIME, ".jpeg": "image/jpeg"}
_ARTIST_PHOTO_BACKFILL_STATE = "backfill-state.json"
_legacy_artist_cache_memo: List[bool] = []   # [present]; the old cache only ever shrinks
_artist_photo_backfill_complete_memo = [False]  # sticky once true


def _artist_photo_backfill_state() -> Dict[str, Any]:
    try:
        return load_json_object(_artist_image_cache_file(_ARTIST_PHOTO_BACKFILL_STATE))
    except ValueError:
        return {}


def _artist_photo_backfill_save(state: Dict[str, Any]) -> None:
    atomic_write_json(_artist_image_cache_file(_ARTIST_PHOTO_BACKFILL_STATE), state, indent=2)
    if state.get("complete"):
        _artist_photo_backfill_complete_memo[0] = True


def _legacy_artist_cache_present() -> bool:
    if not _legacy_artist_cache_memo:
        present = False
        try:
            with os.scandir(ARTIST_IMAGE_CACHE_DIR) as entries:
                present = any(e.name.endswith(".json") and _LEGACY_ARTIST_IMAGE_KEY_RE.match(e.name[:-5])
                              and e.is_file(follow_symlinks=False) for e in entries)
        except OSError:
            pass
        _legacy_artist_cache_memo.append(present)
    return _legacy_artist_cache_memo[0]


def artist_photo_serve_mode() -> str:
    """ARTIST_PHOTO_SERVE_VERIFIED_ONLY, read live: "true" or "auto" (default)."""
    raw = (config_layers.legacy_env_value("ARTIST_PHOTO_SERVE_VERIFIED_ONLY") or "auto").strip().lower()
    return "true" if raw in {"1", "true", "yes", "on"} else "auto"


def artist_photo_verified_only() -> bool:
    if artist_photo_serve_mode() == "true" or _artist_photo_backfill_complete_memo[0]:
        return True
    if _artist_photo_backfill_state().get("complete"):
        _artist_photo_backfill_complete_memo[0] = True
        return True
    return not _legacy_artist_cache_present()


def _legacy_artist_photo_file(key: str, *, gated: bool = False) -> Tuple[str, str]:
    """(path, mime) of an old name-keyed photo while the switch-over allows it
    (``gated``: the caller has just checked artist_photo_verified_only())."""
    if not _LEGACY_ARTIST_IMAGE_KEY_RE.match(key or "") or (not gated and artist_photo_verified_only()):
        return "", ""
    root = os.path.realpath(str(ARTIST_IMAGE_CACHE_DIR))
    meta = load_json_object(Path(root) / f"{key}.json")
    image_name = _s(meta.get("image_file", "") or "")
    ext = Path(image_name).suffix.lower()
    if not image_name or Path(image_name).name != image_name or ext not in _LEGACY_ARTIST_IMAGE_MIME:
        return "", ""
    path = os.path.realpath(os.path.join(root, image_name))
    if os.path.dirname(path) != root or not os.path.isfile(path):
        return "", ""
    return path, _LEGACY_ARTIST_IMAGE_MIME[ext]


def _legacy_artist_photo_url(artist_name: str, *, gated: bool = False) -> str:
    """The old cached photo URL for a Library artist name, or "" (see above)."""
    if not artist_name or (not gated and artist_photo_verified_only()):
        return ""
    base = re.sub(r"[^a-z0-9]+", "-", artist_name.lower()).strip("-")[:80]
    digest = hashlib.sha1(artist_name.strip().lower().encode("utf-8")).hexdigest()[:12]  # noqa: S324 (cache key, not security)
    key = f"{base or 'artist'}-{digest}"
    path, _mime = _legacy_artist_photo_file(key, gated=True)
    return f"/api/artist-image-cache/{key}?v={int(os.path.getmtime(path))}" if path else ""


def _library_artist_mbids() -> List[str]:
    """Every verified Artist MBID the Library can show a photo for: the single
    Artist MBID of each single-artist Beets album, plus the (MBID) stamp of
    each artist folder under MUSIC_ROOT (Lidarr-only artists included).
    Names are never used; a row without an MBID contributes nothing. An
    unreadable MUSIC_ROOT raises (OSError): a partial list must never let a
    backfill run count as complete."""
    ids = set()
    fields = ("albumartist", "artist", "mb_albumartistid", "mb_albumartistids")
    for album in lib.albums([], fields=fields):
        row = {k: getattr(album, k, "") or "" for k in fields}
        ids.add(_album_single_artist_mbid({k: (v if k == "mb_albumartistids" else _s(v)) for k, v in row.items()}))
    with os.scandir(MUSIC_ROOT) as entries:  # OSError propagates: the job fails and is retried
        for entry in entries:
            stamp = _ARTIST_FOLDER_STAMP_RE.search(entry.name)
            if stamp and entry.is_dir(follow_symlinks=False):
                ids.add(_norm_mbid(stamp.group(1)))
    ids.discard("")
    return sorted(ids)


def _backfill_artist_photo(mbid: str) -> str:
    """One backfill step: "verified", "miss" (verified: no photo), "failed"
    (provider could not be asked; retried later) or "rate_limited"."""
    if _verified_artist_photo_info(mbid) or _fetch_verified_artist_photo(mbid, wait=300):
        return "verified"
    if _artist_photo_cooldown_left():
        return "rate_limited"
    meta = _artist_photo_meta(mbid)
    return "miss" if meta.get("miss") and not meta.get("transient") and _artist_photo_miss_fresh(mbid) else "failed"


def _artist_library_identity(artist_name: str, mbid: str = "") -> Tuple[str, str]:
    """(Artist MBID, local album-cover URL) for a Library artist, from Beets alone.

    With ``mbid`` given it is used as is. Otherwise the MBID is the single
    Artist MBID on the single-artist albums whose album artist is this name
    (Beets' own stamped identity, never a provider search); none or several
    means none. The cover fallback is one of that artist's OWN albums by
    MBID, never by name."""
    raw_mbid = _s(mbid).strip()
    mbid = _norm_mbid(raw_mbid)
    if raw_mbid and not mbid:
        return "", ""  # a malformed or special purpose mbid= never falls back to the name
    want = _artist_card_key(artist_name)
    ids: set = set()
    covers: Dict[str, str] = {}
    try:
        fields = ("albumartist", "artist", "artpath", "mb_albumartistid", "mb_albumartistids")
        for album in lib.albums([], fields=fields):
            aid = int(getattr(album, "id", 0) or 0)
            row = {k: getattr(album, k, "") or "" for k in fields}
            row = {k: (v if k == "mb_albumartistids" else _s(v)) for k, v in row.items()}
            album_mbid = _album_single_artist_mbid(row)
            if not aid or not album_mbid:
                continue
            if not mbid and want and _artist_card_key(row["albumartist"] or row["artist"]) == want:
                ids.add(album_mbid)
            if row["artpath"] and album_mbid not in covers:
                covers[album_mbid] = f"/api/albums/{aid}/art"
    except Exception:
        return mbid, covers.get(mbid, "")
    if not mbid and len(ids) == 1:
        mbid = next(iter(ids))
    return mbid, covers.get(mbid, "") if mbid else ""


_RELEASE_ART_MBID_RE = re.compile(r"\A[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z")
_RELEASE_ART_MIME = {".jpg": "image/jpeg", ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp"}


def _release_art_image_ext(blob: bytes) -> str:
    """Extension for a JPEG/PNG/GIF/WebP payload by magic bytes, else "" (SVG, HTML, ...)."""
    if blob[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if blob[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if blob[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
        return ".webp"
    return ""


_RELEASE_ART_NEGATIVE_TTL = 7 * 24 * 3600  # re-check a "no art found" release weekly, not every page load


def _release_art_cache_info(mbid: str) -> Dict[str, Any]:
    if not _RELEASE_ART_MBID_RE.match(mbid or ""):
        return {}
    meta_path = RELEASE_ART_CACHE_DIR / f"{mbid}.json"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if meta.get("miss"):
        if time.time() - float(meta.get("cached_at") or 0) < _RELEASE_ART_NEGATIVE_TTL:
            return {"miss": True}
        return {}
    image_name = _s(meta.get("image_file", "") or "")
    if not image_name or Path(image_name).name != image_name:
        return {}
    image_path = RELEASE_ART_CACHE_DIR / image_name
    if not image_path.exists() or not image_path.is_file():
        return {}
    # Only an image type is ever served. Entries written before the magic-byte
    # check stored the upstream Content-Type, so anything else is re-derived
    # from the file's magic bytes, and a non-image is treated as no entry.
    mime = _s(meta.get("mime", "") or "").split(";", 1)[0].strip().lower()
    if mime not in _RELEASE_ART_MIME.values():
        try:
            with image_path.open("rb") as fh:
                ext = _release_art_image_ext(fh.read(12))
        except OSError:
            ext = ""
        if not ext:
            return {}
        mime = _RELEASE_ART_MIME[ext]
    try:  # evicted or replaced since is_file(): no entry, never a 500 for the whole list
        mtime = int(image_path.stat().st_mtime)
    except OSError:
        return {}
    return {
        "url": f"/api/release-art-cache/{mbid}?v={mtime}",
        "image_file": image_name,
        "path": image_path,
        "mime": mime,
    }


def _release_art_save_miss(mbid: str) -> None:
    try:
        RELEASE_ART_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        (RELEASE_ART_CACHE_DIR / f"{mbid}.json").write_text(
            json.dumps({"miss": True, "cached_at": time.time()}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass


_ALBUM_ART_NAMES = (
    "albumart.jpg", "albumart.jpeg", "albumart.png", "albumart.webp",
    "folder.jpg", "folder.jpeg", "folder.png", "folder.webp",
    "cover.jpg", "cover.jpeg", "cover.png", "cover.webp",
    "front.jpg", "front.jpeg", "front.png", "front.webp",
)


_ART_SUBDIR_NAMES = frozenset({"artwork", "covers", "scans", "art", "images"})


_ART_EXTS = frozenset({'.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp'})


def _move_artwork_to_target(src_dir: Path, album_ids: list, log: list) -> Optional[Path]:
    """Move artwork files from src_dir into the canonical beets album folder.

    Queries the DB to find the target folder, then moves each image file with
    safe conflict naming (cover-1.jpg, cover-2.jpg …).  Identical files that
    are already present at the target are removed from the source without
    copying.  Unknown/non-image files are never touched.

    Returns the resolved target Path if found, otherwise None.
    """
    if not src_dir.is_dir():
        return None

    target_dir: Optional[Path] = None
    for aid in album_ids:
        try:
            items = composite_workflows.find_all_items_by_album_id(int(aid))
            for item in items:
                raw = item.get("path")
                if raw:
                    p = Path(os.fsdecode(raw) if isinstance(raw, bytes) else raw)
                    if p.parent.is_dir():
                        target_dir = p.parent
                        break
            if target_dir:
                break
        except BeetsUnavailableError as ex:
            log.append(f"  [artwork] Engine unavailable for album {aid}: {ex}")
            raise
        except Exception as ex:
            log.append(f"  [artwork] Lookup for album {aid}: {ex}")

    if not target_dir:
        log.append("  [artwork] Cannot find canonical album folder — artwork left in source.")
        return None

    try:
        if target_dir.resolve() == src_dir.resolve():
            return target_dir  # source IS the library folder; nothing to move
    except Exception:
        pass

    # Engine-controlled relocation only (SEC-002 Wave 22 final review,
    # findings #9/#11): the previous local `shutil.move`-based fallback
    # ran whenever the engine call raised or reported non-ok, which meant
    # the engine path (which, before this review, always silently
    # quarantined instead of moving while still reporting success) could
    # mask real artwork loss behind a truthful-looking log line, AND kept
    # a second, parallel, unmigrated local mutation path alive in
    # production. Engine unavailable or Plan/Apply failure now fails
    # closed -- artwork is left in place in src_dir and the caller is
    # told nothing was moved, never silently mutated locally.
    top_level_files = [f for f in src_dir.iterdir() if f.is_file() and f.suffix.lower() in _ART_EXTS]
    subdirs = [d for d in src_dir.iterdir() if d.is_dir() and d.name.lower() in _ART_SUBDIR_NAMES]
    candidates = [{"source": str(f)} for f in top_level_files]
    for d in subdirs:
        candidates.extend({"source": str(f)} for f in sorted(d.rglob("*")) if f.is_file() and f.suffix.lower() in _ART_EXTS)

    if not candidates:
        return target_dir

    try:
        aid = album_ids[0] if album_ids else 0
        plan_res = composite_workflows.plan_album_artwork({
            "mode": "move",
            "album_id": aid,
            "target_dir": str(target_dir),
            "candidates": candidates,
        })
        if not plan_res.get("ok"):
            log.append(f"  [artwork] Engine relocation plan rejected: {plan_res.get('error')} — artwork left in source.")
            return target_dir
        op_id = plan_res.get("operation_id")
        if not op_id:
            return target_dir  # nothing eligible to move
        apply_res = composite_workflows.apply_album_artwork(op_id)
        if not apply_res.get("ok"):
            log.append(f"  [artwork] Engine relocation apply failed: {apply_res.get('error')} — artwork left in source.")
            return target_dir
        log.append(
            f"  [artwork] Engine controlled artwork relocation applied: {target_dir} "
            f"(moved={apply_res.get('moved_count')}, deduped={apply_res.get('quarantined_count')})"
        )
    except (BeetsUnavailableError, BeetsError) as ex:
        log.append(f"  [artwork] Engine unreachable — artwork relocation not performed: {ex}")
        return target_dir
    except Exception as ex:
        _app_logger.error("Artwork relocation: unexpected engine communication failure: %s", ex)
        log.append("  [artwork] Unexpected engine communication failure — artwork relocation not performed.")
        return target_dir

    # Empty subdirectories the engine emptied out are cosmetic cleanup
    # only (not a Beets-library mutation); safe to remove locally.
    for d in subdirs:
        for sub in sorted(d.rglob("*"), reverse=True):
            if sub.is_dir():
                try:
                    sub.rmdir()
                except OSError:
                    pass
        try:
            d.rmdir()
        except OSError:
            pass

    return target_dir


def _album_dir_for_art(album) -> Optional[Path]:
    """Return the album directory under MUSIC_ROOT, if it can be resolved."""
    raw = _get_album_item_dir(album)
    if raw:
        aldir = Path(raw)
        if not aldir.is_absolute():
            aldir = MUSIC_ROOT / raw
        if _path_is_under(aldir, MUSIC_ROOT):
            return aldir

    disc_re = re.compile(r'^(?:disc|cd|disk)\s*\d+$', re.I)
    try:
        for item in album.items():
            raw_path = _s(item.path)
            if not raw_path:
                continue
            p = Path(raw_path)
            if not p.is_absolute():
                p = MUSIC_ROOT / raw_path
            aldir = p.parent
            if disc_re.match(aldir.name):
                aldir = aldir.parent
            if _path_is_under(aldir, MUSIC_ROOT):
                return aldir
    except Exception:
        return None
    return None


def _album_stored_art_path(album) -> Optional[Path]:
    raw = _s(getattr(album, "artpath", "") or "").replace("\x00", "").strip()
    if not raw:
        return None
    p = Path(raw)
    if not p.is_absolute():
        p = MUSIC_ROOT / raw
    return p if _path_is_under(p, MUSIC_ROOT) else None


def _album_path_repair_summary(album) -> Dict[str, Any]:
    total = 0
    outside = 0
    missing = 0
    first_path = ""
    first_outside = ""
    try:
        items = list(album.items()) if album else []
    except Exception:
        items = []
    for item in items:
        raw = _s(getattr(item, "path", "") or "")  # never strip: " (0000)" is a real folder name (D6)
        if not raw:
            continue
        p = Path(raw)
        if not p.is_absolute():
            p = MUSIC_ROOT / raw
        total += 1
        if not first_path:
            first_path = str(p)
        if not _path_is_under(p, MUSIC_ROOT):
            outside += 1
            if not first_outside:
                first_outside = str(p)
        try:
            if not p.exists():
                missing += 1
        except Exception:
            missing += 1
    return {
        "track_count": total,
        "outside_library_count": outside,
        "missing_file_count": missing,
        "first_track_path": first_outside or first_path,
        "path_issue": "outside_library_root" if outside else ("missing_files" if missing else ""),
        "can_move_to_library": bool(outside),
    }


def _album_art_candidates(album) -> List[Path]:
    seen = set()
    candidates: List[Path] = []
    current = _album_stored_art_path(album)
    aldir = _album_dir_for_art(album)
    if current and _path_is_under(current, MUSIC_ROOT) and not current.is_symlink() and not _path_has_symlink_component_under(current, MUSIC_ROOT) and current.exists() and current.is_file():
        seen.add(str(current.resolve(strict=False)))
        candidates.append(current)
    if aldir:
        for name in _ALBUM_ART_NAMES:
            p = aldir / name
            key = str(p.resolve(strict=False))
            if key in seen:
                continue
            if _path_is_under(p, MUSIC_ROOT) and not p.is_symlink() and not _path_has_symlink_component_under(p, MUSIC_ROOT) and p.exists() and p.is_file():
                seen.add(key)
                candidates.append(p)
    return candidates


# D10: one floor for an uploaded cover and a usable one on disk; an upload
# the art scan would then call unusable is refused instead.
MIN_ALBUM_ART_BYTES = 1000


def _usable_album_art_file(path: Optional[Path]) -> bool:
    try:
        return bool(
            path
            and _path_is_under(path, MUSIC_ROOT)
            and not path.is_symlink()
            and not _path_has_symlink_component_under(path, MUSIC_ROOT)
            and path.exists()
            and path.is_file()
            and path.stat().st_size >= MIN_ALBUM_ART_BYTES
        )
    except Exception:
        return False


def _album_art_status(aid: int) -> Optional[Dict[str, Any]]:
    album = lib.get_album(aid)
    if not album:
        return None
    aldir = _album_dir_for_art(album)
    current = _album_stored_art_path(album)
    candidates = _album_art_candidates(album)
    usable = [p for p in candidates if _usable_album_art_file(p)]
    local = current if _usable_album_art_file(current) else (usable[0] if usable else None)
    return {
        "ok": True,
        "album_id": aid,
        "album": _s(getattr(album, "album", "") or ""),
        "albumartist": _s(getattr(album, "albumartist", "") or getattr(album, "artist", "") or ""),
        "album_dir": str(aldir) if aldir else "",
        "art_url": f"/api/albums/{aid}/art",
        "artpath": str(current) if current else "",
        "art_exists": bool(current and current.exists()),
        "local_art_path": str(local) if local else "",
        "has_local_art": bool(local),
        "has_removable_art": bool(candidates),
        "broken_art_count": len(candidates) - len(usable),
        "candidates": [
            {
                "name": p.name,
                "path": str(p),
                "size": p.stat().st_size if p.exists() else 0,
                "usable": _usable_album_art_file(p),
            }
            for p in candidates
        ],
    }


def _album_art_repair_entry(album, status: Optional[Dict[str, Any]] = None,
                            issue: str = "", reason: str = "") -> Dict[str, Any]:
    try:
        aid = int(getattr(album, "id", 0) or 0)
    except Exception:
        aid = 0
    status = status or (_album_art_status(aid) if aid else None) or {}
    aldir = _album_dir_for_art(album) if album else None
    path_summary = _album_path_repair_summary(album)
    has_art = bool(status.get("has_local_art"))
    broken_count = int(status.get("broken_art_count") or 0)
    has_candidates = bool(status.get("has_removable_art") or status.get("candidates"))
    aldir_exists = bool(aldir and aldir.exists())
    if not issue:
        if path_summary.get("outside_library_count"):
            issue = "unresolved"
            reason = reason or f"Track files are outside {MUSIC_ROOT}; move the album into the library before art repair"
        elif not aldir:
            issue = "unresolved"
            reason = reason or "Album folder could not be resolved"
        elif not aldir_exists:
            issue = "unresolved"
            reason = reason or "Album folder no longer exists on disk"
        elif has_candidates and not has_art:
            issue = "broken"
            reason = reason or "Local art candidates exist but none are usable"
        else:
            issue = "missing"
            reason = reason or "No usable local album art found"
    return {
        "album_id": aid,
        "albumartist": _s(getattr(album, "albumartist", "") or getattr(album, "artist", "") or status.get("albumartist", "") or ""),
        "album": _s(getattr(album, "album", "") or status.get("album", "") or ""),
        "year": int(getattr(album, "year", 0) or 0),
        "mb_albumid": _s(getattr(album, "mb_albumid", "") or ""),
        "mb_releasegroupid": _s(getattr(album, "mb_releasegroupid", "") or ""),
        "album_dir": str(aldir) if aldir else _s(status.get("album_dir", "") or ""),
        "artpath": _s(status.get("artpath", "") or getattr(album, "artpath", "") or ""),
        "local_art_path": _s(status.get("local_art_path", "") or ""),
        "has_local_art": has_art,
        "has_removable_art": bool(status.get("has_removable_art")),
        "broken_art_count": broken_count,
        "candidate_count": len(status.get("candidates") or []),
        "track_count": int(path_summary.get("track_count") or 0),
        "outside_library_count": int(path_summary.get("outside_library_count") or 0),
        "missing_file_count": int(path_summary.get("missing_file_count") or 0),
        "first_track_path": _s(path_summary.get("first_track_path") or ""),
        "path_issue": _s(path_summary.get("path_issue") or ""),
        "can_move_to_library": bool(path_summary.get("can_move_to_library")),
        "repair_action": "move_to_library" if path_summary.get("can_move_to_library") else "",
        "issue": issue,
        "reason": reason,
        "actionable": bool(aid and aldir_exists),
        "last_status": "",
        "last_error": "",
        "last_source": "",
    }


def _art_repair_load_last() -> Dict[str, Any]:
    return load_json_object(ART_REPAIR_LAST_FILE)


def _art_repair_save_last(report: Dict[str, Any]) -> None:
    try:
        atomic_write_json(ART_REPAIR_LAST_FILE, report, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        pass


def _art_repair_build_report() -> Dict[str, Any]:
    items: List[Dict[str, Any]] = []
    counts = {"missing": 0, "broken": 0, "unresolved": 0, "total": 0}
    total_albums = 0
    for album in lib.albums([]):
        total_albums += 1
        try:
            aid = int(getattr(album, "id", 0) or 0)
        except Exception:
            aid = 0
        status = _album_art_status(aid) if aid else None
        if status and status.get("has_local_art"):
            continue
        entry = _album_art_repair_entry(album, status)
        issue = entry.get("issue") or "missing"
        counts[issue] = int(counts.get(issue, 0)) + 1
        counts["total"] += 1
        items.append(entry)
    items.sort(key=lambda item: (
        {"unresolved": 0, "broken": 1, "missing": 2}.get(_s(item.get("issue")), 9),
        _s(item.get("albumartist")).lower(),
        _s(item.get("album")).lower(),
    ))
    return {
        "ok": True,
        "generated_at": time.time(),
        "total_albums": total_albums,
        "counts": counts,
        "items": items,
    }


def _art_repair_attach_last_run(report: Dict[str, Any],
                                last_run: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    out = dict(report)
    last = last_run if isinstance(last_run, dict) else _art_repair_load_last()
    by_id: Dict[int, Dict[str, Any]] = {}
    for group_name in ("failed_items", "saved_items", "unresolved_items"):
        for row in last.get(group_name) or []:
            try:
                aid = int(row.get("album_id") or 0)
            except Exception:
                aid = 0
            if aid:
                by_id[aid] = row
    items = []
    for item in out.get("items") or []:
        next_item = dict(item)
        try:
            aid = int(next_item.get("album_id") or 0)
        except Exception:
            aid = 0
        last_item = by_id.get(aid)
        if last_item:
            next_item["last_status"] = _s(last_item.get("status") or "")
            next_item["last_error"] = _s(last_item.get("error") or "")
            next_item["last_source"] = _s(last_item.get("source") or "")
        items.append(next_item)
    out["items"] = items
    out["last_run"] = last
    return out


def _album_art_quarantine_current(aid: int, album, trash_root: Path, log: List[str]) -> Dict[str, Any]:
    aldir = _album_dir_for_art(album)
    current = _album_stored_art_path(album)
    candidates = _album_art_candidates(album)
    if current and _path_is_under(current, MUSIC_ROOT) and not current.is_symlink() and not _path_has_symlink_component_under(current, MUSIC_ROOT) and current.exists() and current.is_file():
        candidates.append(current)
    seen: set = set()
    cand_list: List[Dict[str, str]] = []
    for src in candidates:
        key = str(src.resolve(strict=False))
        if key not in seen and _path_is_under(src, MUSIC_ROOT) and src.exists() and src.is_file() and not src.is_symlink():
            seen.add(key)
            cand_list.append({"source": str(src)})

    if not cand_list:
        return {
            "original_artpath": str(current) if current else "",
            "quarantined_art": [],
            "quarantined_count": 0,
        }

    payload = {
        "mode": "quarantine",
        "album_id": aid,
        "candidates": cand_list,
    }
    try:
        plan_res = composite_workflows.plan_album_artwork(payload)
        if not plan_res.get("ok"):
            log.append(f"  art quarantine engine plan warning: {plan_res.get('error')}")
            return {"original_artpath": str(current) if current else "", "quarantined_art": [], "quarantined_count": 0}
        op_id = plan_res["operation_id"]
        apply_res = composite_workflows.apply_album_artwork(op_id)
        if not apply_res.get("ok"):
            log.append(f"  art quarantine engine apply warning: {apply_res.get('error')}")
            return {"original_artpath": str(current) if current else "", "quarantined_art": [], "quarantined_count": 0}
        log.append(f"  quarantined current art: {len(cand_list)} file(s)")
        return {
            "operation_id": op_id,
            "original_artpath": str(current) if current else "",
            "quarantined_art": cand_list,
            "quarantined_count": len(cand_list),
        }
    except Exception as ex:
        log.append(f"  art quarantine warning: {ex}")
        return {
            "original_artpath": str(current) if current else "",
            "quarantined_art": [],
            "quarantined_count": 0,
        }


def _album_art_restore_quarantine(aid: int, quarantine: Dict[str, Any], log: List[str]) -> int:
    op_id = quarantine.get("operation_id")
    if op_id:
        try:
            res = composite_workflows.rollback_album_artwork(op_id)
            if res.get("ok"):
                restored = int(res.get("files_restored") or 0)
                log.append(f"  restored previous art: {restored} file(s)")
                return restored
        except Exception as ex:
            log.append(f"  art restore warning: {ex}")
    return 0


def _repair_album_art(aid: int, log: List[str], cancel_event=None,
                      cfg: str = "", env: Optional[Dict[str, str]] = None,
                      force: bool = False,
                      trash_root: Optional[Path] = None) -> Dict[str, Any]:
    album = lib.get_album(aid)
    if not album:
        return {
            "album_id": aid,
            "albumartist": "",
            "album": "",
            "status": "failed",
            "source": "",
            "error": "Album not found",
        }
    entry = _album_art_repair_entry(album)
    artist_name = _s(entry.get("albumartist") or "")
    album_name = _s(entry.get("album") or "")
    quarantine: Dict[str, Any] = {}
    if entry.get("has_local_art") and not force:
        return {**entry, "status": "skipped", "source": "local", "error": ""}
    if not entry.get("actionable"):
        return {**entry, "status": "unresolved", "source": "", "error": entry.get("reason") or "Album folder could not be resolved"}
    if force:
        quarantine = _album_art_quarantine_current(
            aid,
            album,
            trash_root or (METADATA_CACHE_ROOT / "album-art-rebuild-trash" / time.strftime("%Y%m%d-%H%M%S")),
            log,
        )
        if quarantine.get("quarantined_count"):
            log.append(f"  removed current art before fresh fetch ({quarantine.get('quarantined_count')} file(s))")

    key = f"{artist_name.lower()}::{album_name.lower()}"
    with _album_art_cache_lock:
        cached = _album_art_cache.get(key)
    url = cached or _fetch_album_art(artist_name, album_name)
    if url:
        with _album_art_cache_lock:
            _album_art_cache[key] = url
    expected_rgid = _album_art_expected_release_group(album)
    saved_path = _save_art_to_disk(
        url,
        aid,
        expected_mb_releasegroupid=expected_rgid,
        source="discogs",
        log=log,
    ) if url else ""
    if not saved_path:
        error = "Discogs fallback download failed" if url else "No art found by fetchart or Discogs fallback"
        restored = _album_art_restore_quarantine(aid, quarantine, log) if quarantine else 0
        return {
            **entry,
            "status": "failed",
            "source": "discogs" if url else "",
            "error": error,
            **quarantine,
            "restored_current_art": restored,
        }

    return {
        **_album_art_repair_entry(album, _album_art_status(aid)),
        "status": "saved",
        "source": "discogs",
        "error": "",
        "saved_path": saved_path,
        **quarantine,
    }


# ── Album art cache (Discogs) ─────────────────────────────────────────────────
_album_art_cache: Dict[str, str] = {}


_album_art_cache_lock = threading.Lock()


def _fetch_album_art(artist: str, album: str) -> str:
    """Fetch album cover URL from Discogs. Returns empty string if not found."""

    if not DISCOGS_TOKEN:
        return ""
    q = _up.urlencode({
        "q":       f"{artist} {album}".strip(),
        "type":    "release",
        "per_page": 3, "page": 1,
    })
    headers = {"User-Agent": "BeetsWebControl/1.0",
               "Authorization": f"Discogs token={DISCOGS_TOKEN}"}
    try:
        req = _ur.Request(f"https://api.discogs.com/database/search?{q}", headers=headers)
        with provider_boundary.opened("discogs", req, timeout=10) as r:
            results = json.loads(r.read()).get("results") or []
        if results:
            return results[0].get("cover_image") or results[0].get("thumb") or ""
    except Exception:
        pass
    return ""


_ALBUM_ART_UPLOAD_MAX_BYTES = 15 * 1024 * 1024
_ALBUM_ART_PILLOW_FORMATS = ("JPEG", "PNG", "WEBP")


_ALBUM_ART_MAX_PIXELS = 50_000_000


_ALBUM_ART_MAX_DIMENSION = 12_000


class AlbumArtRequestError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def _validate_album_art_bytes(data: bytes) -> Dict[str, Any]:
    if not data or len(data) < 32:
        raise AlbumArtRequestError("Cover image is empty or too small", 400)
    if len(data) > _ALBUM_ART_UPLOAD_MAX_BYTES:
        raise AlbumArtRequestError("Cover image must be 15 MB or smaller", 400)
    try:
        from PIL import Image, UnidentifiedImageError
        Image.MAX_IMAGE_PIXELS = _ALBUM_ART_MAX_PIXELS
    except Exception as exc:
        raise AlbumArtRequestError("Image validation is unavailable", 500) from exc
    try:
        # formats= restricts Pillow to the decoders for the accepted types, so
        # an attacker-supplied PSD/FITS/GD/McIdas/... payload never reaches
        # its (historically memory-unsafe) parser.
        try:
            image_cm = Image.open(io.BytesIO(data), formats=_ALBUM_ART_PILLOW_FORMATS)
        except UnidentifiedImageError as exc:
            if _sniff_unsupported_image_format(data, ("JPEG", "PNG", "WEBP")):
                raise AlbumArtRequestError("Unsupported image type; use JPEG, PNG, or WebP", 400) from exc
            raise AlbumArtRequestError("Cover image could not be safely decoded", 400) from exc
        with image_cm as image:
            image_format = (image.format or "").upper()
            width, height = image.size
            frames = int(getattr(image, "n_frames", 1) or 1)
            if image_format not in {"JPEG", "PNG", "WEBP"}:
                raise AlbumArtRequestError("Unsupported image type; use JPEG, PNG, or WebP", 400)
            if frames != 1 or bool(getattr(image, "is_animated", False)):
                raise AlbumArtRequestError("Animated artwork is not supported", 400)
            if width < 1 or height < 1:
                raise AlbumArtRequestError("Image dimensions are invalid", 400)
            if width > _ALBUM_ART_MAX_DIMENSION or height > _ALBUM_ART_MAX_DIMENSION:
                raise AlbumArtRequestError("Image dimensions exceed the limit", 400)
            if width * height > _ALBUM_ART_MAX_PIXELS:
                raise AlbumArtRequestError("Image pixel count exceeds the limit", 400)
            image.verify()
    except AlbumArtRequestError:
        raise
    except Exception as exc:
        raise AlbumArtRequestError("Cover image could not be safely decoded", 400) from exc
    if len(data) < MIN_ALBUM_ART_BYTES:  # D10: the art scan would call a smaller cover unusable
        raise AlbumArtRequestError(f"Cover image is too small (under {MIN_ALBUM_ART_BYTES} bytes)", 400)
    return {"format": image_format, "width": width, "height": height, "bytes": len(data)}


def _album_art_download_error(exc: BaseException) -> "AlbumArtRequestError":
    """Say why the image could not be fetched (IA-20): the image host's own
    refusal is the caller's to fix (4xx); an unreachable or failing host is
    a gateway problem (502/504), and a throttling host asks to retry (503)."""
    err = provider_boundary.classify_exception(exc)
    outcome = err.outcome
    if outcome == provider_boundary.ProviderOutcome.RATE_LIMITED:
        return AlbumArtRequestError("The image host is rate limiting requests; try again later", 503)
    if outcome == provider_boundary.ProviderOutcome.AUTHENTICATION_ERROR:
        return AlbumArtRequestError(f"The image host refused access (HTTP {err.status_code})", 400)
    if err.status_code == 404:
        return AlbumArtRequestError("No image at that URL (HTTP 404)", 400)
    if outcome == provider_boundary.ProviderOutcome.REJECTED and err.status_code is not None:
        return AlbumArtRequestError(f"The image host refused the request (HTTP {err.status_code})", 400)
    if outcome == provider_boundary.ProviderOutcome.TRANSIENT_ERROR and "timed out" in str(err):
        return AlbumArtRequestError("The image host did not respond in time", 504)
    if outcome == provider_boundary.ProviderOutcome.UNAVAILABLE and err.status_code is not None:
        return AlbumArtRequestError(f"The image host is unavailable (HTTP {err.status_code})", 502)
    return AlbumArtRequestError("Could not reach the image host", 502)


def _download_album_art_bytes(image_url: str) -> Tuple[bytes, Dict[str, Any]]:
    parsed = urllib.parse.urlparse(image_url or "")
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise AlbumArtRequestError("Valid http(s) image URL required", 400)
    try:
        resolve_public_target(image_url)
    except OutboundPolicyError as exc:
        raise AlbumArtRequestError("Image URL is not allowed", 400) from exc
    try:
        with provider_boundary.opened_public("artwork", image_url, timeout=15, headers=_IMAGE_FETCH_HEADERS,
                                             max_bytes=_ALBUM_ART_UPLOAD_MAX_BYTES + 1) as resp:
            ctype = _s(resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype and not ctype.startswith("image/"):
                raise AlbumArtRequestError("That URL is not an image", 400)
            data = resp.read(_ALBUM_ART_UPLOAD_MAX_BYTES + 1)
    except AlbumArtRequestError:
        raise
    except OutboundPolicyError as exc:
        raise AlbumArtRequestError("Image URL is not allowed", 400) from exc
    except Exception as exc:
        raise _album_art_download_error(exc) from exc
    info = _validate_album_art_bytes(data)
    return data, info


def _album_art_path_text(value: Any) -> str:
    return _s(value).strip().replace("\\", "/").rstrip("/")


def _album_art_album_id(album) -> int:
    try:
        return int(getattr(album, "id", 0) or 0)
    except Exception:
        return 0


def _resolve_album_art_request_album(body: Dict[str, Any]):
    raw_id = body.get("album_id") or body.get("albumId") or body.get("aid")
    if raw_id not in (None, ""):
        try:
            aid = int(raw_id)
        except Exception as exc:
            raise AlbumArtRequestError("Invalid album ID", 400) from exc
        album = lib.get_album(aid)
        if not album:
            raise AlbumArtRequestError("Album not found", 404)
        return aid, album

    artist = _s(body.get("artist") or "").strip().casefold()
    album_name = _s(body.get("album") or "").strip().casefold()
    supplied_dir = _album_art_path_text(body.get("aldir") or "")
    if not (artist or album_name):
        raise AlbumArtRequestError("album_id or artist/album is required", 400)
    matches = []
    for candidate in lib.albums([]):
        cand_artist = _s(getattr(candidate, "albumartist", "") or getattr(candidate, "artist", "")).strip().casefold()
        cand_album = _s(getattr(candidate, "album", "") or "").strip().casefold()
        if artist and cand_artist != artist:
            continue
        if album_name and cand_album != album_name:
            continue
        if supplied_dir:
            trusted_dir = _album_dir_for_art(candidate)
            if not trusted_dir or _album_art_path_text(str(trusted_dir)) != supplied_dir:
                continue
        aid = _album_art_album_id(candidate)
        if aid:
            matches.append((aid, candidate))
    if len(matches) != 1:
        raise AlbumArtRequestError("A unique album_id is required for artwork updates", 400)
    return matches[0]


def _album_art_expected_release_group(album) -> str:
    return _s(getattr(album, "mb_releasegroupid", "") or "").strip().lower()


def _replace_album_art_bytes(album_id: int, data: bytes, *, source: str,
                             expected_mb_releasegroupid: str = "",
                             log: Optional[List[str]] = None) -> Dict[str, Any]:
    _validate_album_art_bytes(data)
    encoded = base64.b64encode(data).decode("ascii")
    try:
        result = composite_workflows.replace_album_art(
            album_id,
            encoded,
            source=source,
            expected_mb_releasegroupid=expected_mb_releasegroupid,
        )
    except Exception as exc:
        raise RuntimeError("Could not update album artwork") from exc
    if not result.get("ok"):
        # A refusal carries our own fixed text (composite_workflows), never engine text.
        if result.get("mutated") is False or result.get("code") in {"identity_changed", "not_found", "invalid_image"}:
            raise AlbumArtRequestError(_s(result.get("error")) or "Could not update album artwork", 409)
        raise RuntimeError("Could not update album artwork")
    if log is not None:
        log.append(f"Saved cover art: {Path(_s(result.get('artpath') or '')).name or 'albumart.jpg'}")
    return result


def _replace_album_art_from_url(album_id: int, image_url: str, *, source: str,
                                expected_mb_releasegroupid: str = "",
                                log: Optional[List[str]] = None) -> Dict[str, Any]:
    data, _info = _download_album_art_bytes(image_url)
    return _replace_album_art_bytes(
        album_id,
        data,
        source=source,
        expected_mb_releasegroupid=expected_mb_releasegroupid,
        log=log,
    )


def _save_art_to_disk(image_url: str, album_id: int, *, expected_mb_releasegroupid: str = "",
                      source: str = "discogs", log: Optional[List[str]] = None) -> str:
    """Compatibility wrapper: download art and delegate the write to the Beets engine."""
    try:
        result = _replace_album_art_from_url(
            int(album_id),
            image_url,
            source=source,
            expected_mb_releasegroupid=expected_mb_releasegroupid,
            log=log,
        )
        return _s(result.get("artpath") or "")
    except Exception:
        return ""


def _fetch_artwork_after_retag(aid: int, mb_albumid: str, log: List[str],
                               cancel_event=None) -> Dict[str, Any]:
    """Verify the persisted MusicBrainz identity, then fetch artwork.

    An as-is import can't be relied on for artwork -- it initially lacks the
    finalized MusicBrainz identity fetchart's sources search against. Only
    run it once mbsync/write/move/recording-ID repair have all completed
    and the album's persisted mb_albumid actually matches what this job
    just imported; reuses the same single-album repair path as the manual
    Album Art Repair retry action (POST /api/albums/<aid>/fetch-art), which
    already verifies actual on-disk art after the fetch, not just rc==0.

    Never raises for an artwork failure -- artwork is optional and must not
    undo a successfully imported and verified album -- except to propagate
    a genuine job cancellation.
    """
    identity_verified = False
    try:
        verify_album = lib.get_album(int(aid))
        identity_verified = bool(
            verify_album
            and _s(getattr(verify_album, "mb_albumid", "")).strip().lower() == mb_albumid.strip().lower()
        )
    except Exception as ex:
        log.append(f"  [identity] verification warning: {_redact_security_text(ex)}")

    artwork_status = "skipped_identity_unverified"
    artwork_retryable = False
    if identity_verified:
        try:
            art_result = _repair_album_art(int(aid), log, cancel_event=cancel_event)
        except Exception as ex:
            art_result = {"status": "failed", "error": _s(ex)}
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("cancelled")
        art_status = art_result.get("status")
        if art_status == "saved":
            artwork_status = "fetched"
            saved_path = _s(art_result.get("saved_path") or "")
            log.append(f"  Artwork: fetched{f' ({Path(saved_path).name})' if saved_path else ''}.")
        elif art_status == "skipped":
            artwork_status = "already_present"
            log.append("  Artwork: already present.")
        else:
            artwork_status = "failed"
            artwork_retryable = True
            reason = _redact_security_text(art_result.get("error") or "no art found")
            log.append(f"  Artwork: failed — {reason}. Retry artwork from Album Art Repair.")
    else:
        log.append("  Artwork: skipped — MusicBrainz identity was not verified as persisted.")

    return {
        "identity_verified": identity_verified,
        "artwork_status": artwork_status,
        "artwork_retryable": artwork_retryable,
    }


def _get_album_item_dir(album: Any) -> str:
    """Safely extract directory path from native Beets Album, RemoteAlbum, or dict."""
    if album is None:
        return ""
    val = getattr(album, "item_dir", None) if not isinstance(album, dict) else album.get("item_dir")
    if callable(val):
        try:
            text = _s(val())
        except ValueError:
            text = ""
        if text:
            return text
    elif val is not None:
        text = _s(val)
        if text:
            return text
    if isinstance(album, dict):
        return _s(album.get("path", ""))
    return _s(getattr(album, "path", ""))
