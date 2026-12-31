"""AcoustID provider: fingerprint lookups, caching and identity evidence (ARCH-001).
"""

from __future__ import annotations

import difflib, hashlib, json, os, re, sys
from backend.matching import AcoustIDStatus, artist_pair_similarity, normalize_track_title_for_matching, similarity as _canonical_similarity
from backend.matching import acoustid_evidence_from_hits
from backend.matching.recording import ACOUSTID_MIN_SCORE
from backend.matching.track_alignment import _hit_score
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from backend.app_runtime import METADATA_CACHE_ROOT, MUSIC_ROOT, _s
from backend.app_runtime import _norm, _normalize_name
from backend.matching import verify_audio_against_request
from helpers_mb import acoustid_lookup_outcome
from backend.provider_boundary import ProviderOutcome, ProviderResult
import backend.recording_review as recording_review
from backend.title_normalize import split_ws_led

# ── ARCH-001 extracted code ──


def _read_file_media_tags(path: Any) -> Dict[str, Any]:
    """Read media tags directly from an audio file (mutagen; beets.mediafile
    if genuinely present, e.g. under unit tests) -- never a remote call.
    Web Manager reads staged/unimported files' tags locally; only stock
    Beets ever owns library tag state."""
    p_str = str(path)
    sys_mods = sys.modules if "sys" in globals() else __import__("sys").modules
    if "beets.mediafile" in sys_mods and hasattr(sys_mods["beets.mediafile"], "MediaFile"):
        try:
            mf = sys_mods["beets.mediafile"].MediaFile(p_str)
            return {
                "title": getattr(mf, "title", "") or "",
                "artist": getattr(mf, "artist", "") or "",
                "album": getattr(mf, "album", "") or "",
                "albumartist": getattr(mf, "albumartist", "") or "",
                "year": str(getattr(mf, "year", "") or ""),
                "track": getattr(mf, "track", "") or "",
                "disc": getattr(mf, "disc", "") or "",
                "mb_trackid": getattr(mf, "mb_trackid", "") or "",
                "mb_albumid": getattr(mf, "mb_albumid", "") or "",
                "mb_releasegroupid": getattr(mf, "mb_releasegroupid", "") or "",
                "mb_albumartistid": getattr(mf, "mb_albumartistid", "") or "",
                "mb_artistid": getattr(mf, "mb_artistid", "") or "",
                "genre": getattr(mf, "genre", "") or "",
            }
        except Exception:
            pass
    try:
        import mutagen
        f = mutagen.File(p_str, easy=True)
        if f is not None:
            return {
                "title": (f.get("title") or [""])[0],
                "artist": (f.get("artist") or [""])[0],
                "album": (f.get("album") or [""])[0],
                "albumartist": (f.get("albumartist") or [""])[0],
                "year": (f.get("date") or [""])[0],
                "track": (f.get("tracknumber") or [""])[0],
                "disc": (f.get("discnumber") or [""])[0],
                # MusicBrainz identity tags survive the slskd stage rename and are
                # genuine embedded evidence (ARCH-030 B1). mutagen's easy map
                # exposes them under the musicbrainz_* keys. ``musicbrainz_trackid``
                # is the RECORDING MBID (F1-RECID): the PRODUCTION reader must read
                # it so a contradicting embedded recording id can veto an otherwise
                # corroborated NO_RESULT slot (ADR-0007 req-5).
                "mb_trackid": (f.get("musicbrainz_trackid") or [""])[0],
                "mb_releasegroupid": (f.get("musicbrainz_releasegroupid") or [""])[0],
                "mb_albumartistid": (f.get("musicbrainz_albumartistid") or [""])[0],
                "mb_artistid": (f.get("musicbrainz_artistid") or [""])[0],
                "genre": (f.get("genre") or [""])[0],
            }
    except Exception:
        pass
    return {}


def embedded_identity_for_file(path: Any) -> Dict[str, str]:
    """ARCH-030 B1 producer: the embedded MusicBrainz identity of a staged file
    for the Option-C slot-corroboration gate (music-identity consumes it).

    Embedded tags survive slskd's ``_target_dest`` rename, so they are genuine
    evidence that is INDEPENDENT of the (laundered) staged filename. Shape --
    exactly as pinned for ``file_embedded_ids`` values::

        {"title", "mb_releasegroupid", "mb_albumartistid", "mb_artistid",
         "mb_recording_id", "track", "disc"}

    ``mb_recording_id`` is the embedded RECORDING MBID (F1-RECID): a NO_RESULT
    file whose RG+artist+title all corroborate the target but whose recording id
    is a DIFFERENT recording (e.g. a deluxe/remaster take of a same-titled
    intro/outro) must go to review, not auto-insert (ADR-0007 req-5). ``track``
    and ``disc`` are the embedded position, an evidence source INDEPENDENT of the
    circular staged filename (F1-POSITION).

    Returns ``{}`` when the file carries NO readable MusicBrainz identity tag;
    the gate treats an absent entry as "cannot corroborate" -> manual review.
    A bare title with no MB id is not enough to corroborate, so it also yields
    ``{}``."""
    tags = _read_file_media_tags(path)
    rgid = _s(tags.get("mb_releasegroupid")).strip().lower()
    albumartistid = _s(tags.get("mb_albumartistid")).strip().lower()
    artistid = _s(tags.get("mb_artistid")).strip().lower()
    if not (rgid or albumartistid or artistid):
        return {}
    return {
        "title": _s(tags.get("title")).strip(),
        "mb_releasegroupid": rgid,
        "mb_albumartistid": albumartistid,
        "mb_artistid": artistid,
        "mb_recording_id": _s(tags.get("mb_trackid")).strip().lower(),
        "track": _s(tags.get("track")).strip(),
        "disc": _s(tags.get("disc")).strip(),
    }


def embedded_identity_map_for_folder(folder: Any) -> Dict[str, Dict[str, str]]:
    """ARCH-030 B1 producer: ``{staged_abs_path -> embedded_identity_for_file()}``
    for every audio file in a staged recovery folder.

    Each audio file gets an entry; a file with no readable MB tag maps to ``{}``
    so the gate can see it cannot corroborate (-> manual). The recovery gate may
    instead call ``embedded_identity_for_file`` per path it already iterates."""
    out: Dict[str, Dict[str, str]] = {}
    try:
        base = Path(folder)
        for p in sorted(base.rglob("*")):
            # SEC-007/#325: refuse symlinked entries so untrusted staged/download
            # content cannot redirect a tag read outside the scanned folder,
            # mirroring the symlink-refusing staged copy (_staged_copy_nofollow).
            # rglob already does not recurse into symlinked dirs (py3.12/3.13);
            # this also drops a planted symlinked audio FILE at the leaf.
            if p.is_symlink():
                continue
            if p.is_file() and p.suffix.lower() in AUDIO_EXTS:
                out[str(p)] = embedded_identity_for_file(p)
    except Exception:
        return out
    return out


_ACOUSTID_FILE_CACHE_DIR = METADATA_CACHE_ROOT / "acoustid"

#: Bump when _acoustid_parse_candidates changes what a cached match holds.
#: A cached match with an older (or no) parse version is looked up again the
#: next time its file is read -- lazily, one file at a time, through the
#: AcoustID rate limiter; no bulk refresh. 2: release ids nested in
#: releasegroups[].releases (meta=releasegroups) are read.
ACOUSTID_PARSE_VERSION = 2


def _audio_cache_file_identity(file_path: str) -> Tuple[Optional[Path], Optional[str]]:
    """Return stable cache path/key parts for an unchanged readable audio file."""
    try:
        path = Path(file_path).resolve(strict=False)
        st = path.stat()
        cache_key = hashlib.sha1(
            # v3 (QA 0.4.0 B2): v2 entries may hold a "no match" written when
            # fpcalc's non-zero exit was misread as unfingerprintable audio.
            f"v3|{path}|{st.st_size}|{getattr(st, 'st_mtime_ns', int(st.st_mtime * 1_000_000_000))}".encode("utf-8")
        ).hexdigest()
        return path, cache_key
    except OSError:
        return None, None


def _acoustid_lookup_cached_outcome(file_path: str) -> ProviderResult:
    """AcoustID lookup through the file-level disk cache, as a typed result.

    The cache is keyed by resolved path + size + mtime_ns and never expires
    (a changed file gets a new key). Only real answers -- confirmed or
    no_result -- are cached; an outage, throttle, rejected key or timeout is
    returned as such and NOT cached, so it can never become a permanent
    "no match"."""
    path, cache_key = _audio_cache_file_identity(file_path)
    if not path or not cache_key:
        return ProviderResult("acoustid", ProviderOutcome.NO_RESULT, data=[], message="file not readable")
    cache_path = _ACOUSTID_FILE_CACHE_DIR / cache_key[:2] / f"{cache_key}.json"
    stale: Optional[ProviderResult] = None
    if cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(cached, dict):  # v2: {"data","duration"} (ADR-0007 slot tier)
                data = cached.get("data") or []
                ev = {"duration": cached["duration"]} if cached.get("duration") else {}
                hit = ProviderResult("acoustid",
                                     ProviderOutcome.CONFIRMED if data else ProviderOutcome.NO_RESULT,
                                     data=data, from_cache=True, attempts=0, evidence=ev)
                # A no-match is unaffected by the parser; a match parsed
                # before ACOUSTID_PARSE_VERSION lacks its release ids.
                if not data or cached.get("parse") == ACOUSTID_PARSE_VERSION:
                    return hit
                stale = hit
            elif isinstance(cached, list):  # legacy: bare list of hits
                hit = ProviderResult("acoustid", ProviderOutcome.CONFIRMED if cached else ProviderOutcome.NO_RESULT,
                                     data=cached, from_cache=True, attempts=0)
                if not cached:
                    return hit
                stale = hit
        except Exception:
            pass

    result = acoustid_lookup_outcome(str(path))
    if result.outcome in (ProviderOutcome.CONFIRMED, ProviderOutcome.NO_RESULT):
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"data": result.data or [], "duration": (result.evidence or {}).get("duration"),
                       "parse": ACOUSTID_PARSE_VERSION}
            cache_path.write_text(json.dumps(payload), encoding="utf-8")
        except Exception:
            pass
    elif stale is not None:
        # Re-lookup not answered (outage, throttle): the old entry's recording
        # ids are still right, only its release ids are missing.
        return stale
    return result


#: Fingerprint statuses for a lookup that never got an answer (D5/#252 NF-2).
#: "Not checked" is not "no recording": these are never NO_RESULT, never
#: cached, and never negative identity evidence.
ACOUSTID_FAILURE_MESSAGES = {
    "not_configured": "AcoustID not configured (set ACOUSTID_API_KEY); fingerprints were not checked.",
    "auth_failed": "AcoustID rejected the API key (check ACOUSTID_API_KEY); fingerprints were not checked.",
    # #297 N3: this status also covers a missing, timed-out or failed fpcalc.
    "lookup_failed": ("AcoustID lookup failed (service unavailable or rate limited, or fpcalc missing, "
                      "timed out or unable to fingerprint the file); fingerprints were not checked."),
}


def acoustid_failure_status(result: ProviderResult) -> str:
    """"" for a real answer, else why no answer was obtained."""
    if result.answered:
        return ""
    if result.outcome == ProviderOutcome.NOT_CONFIGURED:
        return "not_configured"
    if result.outcome == ProviderOutcome.AUTHENTICATION_ERROR:
        return "auth_failed"
    return "lookup_failed"


def _acoustid_lookup_cached(file_path: str) -> List[Dict[str, Any]]:
    """AcoustID candidates for a file (cached answers only; see
    _acoustid_lookup_cached_outcome). Returns [] when there is no match AND
    when the provider could not be asked -- callers that must distinguish
    those use the _outcome variant."""
    return list(_acoustid_lookup_cached_outcome(file_path).data or [])


def _audio_identity_score(candidate: Dict[str, Any]) -> float:
    """0..1 display score; integer scores are percents (canonical rule)."""
    from backend.matching.track_alignment import acoustid_score_percent
    return round(acoustid_score_percent(candidate.get("score")) / 100.0, 3)


def _audio_identity_compact_candidate(candidate: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "score": _audio_identity_score(candidate),
        "acoustid_id": _s(candidate.get("acoustid_id") or ""),
        "mb_trackid": _s(candidate.get("mb_trackid") or ""),
        "mb_releasegroupid": _s(candidate.get("mb_releasegroupid") or ""),
        "title": _s(candidate.get("title") or ""),
        "artist": _s(candidate.get("artist") or ""),
        "album": _s(candidate.get("album") or ""),
        "year": _s(candidate.get("year") or ""),
        "source": _s(candidate.get("source") or "acoustid"),
        "recording_duration": candidate.get("recording_duration"),
        "release_group_secondary_types": list(candidate.get("release_group_secondary_types") or []),
    }


def _audio_identity_decision(file_path: str, *, expected_artist: str = "",
                             expected_title: str = "",
                             expected_mb_trackid: str = "",
                             text_match: Optional[Dict[str, Any]] = None,
                             acoustid_candidates: Optional[List[Dict[str, Any]]] = None,
                             expected_duration_ms: Any = None,
                             expected_disambiguation: str = "",
                             disambiguation_fn: Any = None) -> Dict[str, Any]:
    """Shared AcoustID-first identity decision for file-level workflow gates.

    ``expected_duration_ms`` / ``expected_disambiguation`` (the wanted MB
    recording's length and disambiguation) feed the equivalent-recording rule
    (backend.matching.recording.EQUIVALENT_RECORDING_RULE); without a length
    that rule cannot accept."""
    path_text = _s(file_path).strip()
    text_match = text_match or {}
    result: Dict[str, Any] = {
        "fingerprint_status": "not_attempted",
        "acoustid_status": "not_attempted",
        "acoustid_match_score": 0.0,
        "acoustid_id": "",
        "mb_recording_id_candidate": "",
        "mb_release_group_id_candidate": "",
        "metadata_agreement": "unchecked",
        "ai_assessment": "Fingerprint evidence has not been evaluated.",
        "final_confidence": "low",
        "decision_reason": "Audio identity was not checked.",
        "conflicts": [],
        "final_action": "review",
        "identity_status": "review_required",
        "candidates": [],
    }
    if not path_text:
        result.update({
            "fingerprint_status": "failed",
            "acoustid_status": "failed",
            "decision_reason": "No audio file path was available for fingerprinting.",
            "ai_assessment": "Review required because no readable audio path was available.",
        })
        return result
    path = Path(path_text)
    if not path.is_file():
        result.update({
            "fingerprint_status": "failed",
            "acoustid_status": "failed",
            "decision_reason": "Audio file is missing; fingerprinting could not run.",
            "ai_assessment": "Review required because the audio file is not readable.",
        })
        return result
    if not os.access(str(path), os.R_OK):
        result.update({
            "fingerprint_status": "failed",
            "acoustid_status": "failed",
            "decision_reason": "Audio file is not readable; fingerprinting could not run.",
            "ai_assessment": "Review required because the audio file is not readable.",
        })
        return result

    file_duration = None
    try:
        if acoustid_candidates is not None:
            candidates = acoustid_candidates
        else:
            from backend.acoustid_service import ACOUSTID_FAILURE_MESSAGES, acoustid_failure_status  # self-import: tests AST-extract this function
            lookup = _acoustid_lookup_cached_outcome(str(path))
            failure = acoustid_failure_status(lookup)
            if failure:
                result.update({
                    "fingerprint_status": failure,
                    "acoustid_status": failure,
                    "decision_reason": ACOUSTID_FAILURE_MESSAGES[failure],
                    "ai_assessment": "Review required because the fingerprint could not be checked.",
                    "conflicts": [f"acoustid_{failure}"],
                })
                return result
            candidates = lookup.data
            file_duration = (lookup.evidence or {}).get("duration")
    except Exception as ex:
        result.update({
            "fingerprint_status": "failed",
            "acoustid_status": "failed",
            "decision_reason": f"AcoustID lookup failed: {ex}",
            "ai_assessment": "Review required because fingerprint lookup failed.",
            "conflicts": ["acoustid_lookup_failed"],
        })
        return result

    candidates = list(candidates or [])
    result["candidates"] = [_audio_identity_compact_candidate(c) for c in candidates[:5]]
    if not candidates:
        result.update({
            "fingerprint_status": "no_result",
            "acoustid_status": "no_result",
            "metadata_agreement": "degraded",
            "decision_reason": "No AcoustID candidate was returned for the readable audio file.",
            "ai_assessment": "Review required; text metadata alone is not enough to verify this audio.",
            "conflicts": ["no_acoustid_result"],
        })
        return result

    top = candidates[0]
    result.update({
        "fingerprint_status": "matched",
        "acoustid_status": "candidate",
        "acoustid_match_score": _audio_identity_score(top),
        "acoustid_id": _s(top.get("acoustid_id") or ""),
        "mb_recording_id_candidate": _s(top.get("mb_trackid") or ""),
        "mb_release_group_id_candidate": _s(top.get("mb_releasegroupid") or ""),
    })

    # ARCH-002: the accept/review/reject verdict is canonical
    # (backend.matching.verify_audio_against_request): canonical AcoustID
    # score floor and ambiguity window, and an expected Recording ID that the
    # fingerprint contradicts is never accepted on title/artist text.
    embedded_mbid = ""
    if _s(expected_mb_trackid).strip():
        # The file's own embedded Recording ID is evidence too: one naming a
        # third recording blocks the equivalent-recording rule.
        try:
            from backend.acoustid_service import _read_file_media_tags  # self-import: tests AST-extract this function
            embedded_mbid = _s(_read_file_media_tags(path).get("mb_trackid") or "").strip().lower()
        except Exception:
            embedded_mbid = ""
    if disambiguation_fn is None:
        import helpers_mb  # late lookup: tests patch helpers_mb.mb_recording_disambiguation
        disambiguation_fn = helpers_mb.mb_recording_disambiguation
    verdict = verify_audio_against_request(
        candidates,
        expected_title=_s(expected_title).strip(),
        expected_artist=_s(expected_artist).strip(),
        expected_recording_id=_s(expected_mb_trackid).strip().lower(),
        similarity_fn=_canonical_similarity,
        expected_duration_ms=expected_duration_ms,
        expected_disambiguation=_s(expected_disambiguation).strip(),
        embedded_recording_id=embedded_mbid,
        file_duration_s=file_duration,
        disambiguation_fn=disambiguation_fn,
    )
    chosen = next(
        (c for c in candidates if _s(c.get("mb_trackid") or "").strip().lower() == verdict.get("recording_id")),
        top,
    )
    result.update(recording_review.audio_identity_fields(
        verdict, chosen, text_match, acoustid_score=_audio_identity_score(chosen),
    ))
    return result


def _acoustid_verify_match(file_path: str, artist: str, title: str) -> str:
    """Verify an audio file matches the expected artist/title via AcoustID fingerprint.

    Returns:
      "confirmed"  – fingerprint agrees with the expected artist/title
      "mismatch"   – fingerprint found but disagrees (different song)
      "unverified" – no fingerprint available (fpcalc absent, API error, no
                     result), only hits below the canonical score floor, or
                     a top tier that is only partly the expected song

    MI-13: only the confident top tier counts (score >= ACOUSTID_MIN_SCORE,
    within the shared 3-point window of the best hit); "confirmed" needs
    every recording in that tier to be the expected song.
    """
    if not file_path:
        return "unverified"
    try:
        cands = _acoustid_lookup_cached(file_path)
    except Exception:
        return "unverified"
    from backend.acoustid_service import _acoustid_top_tier  # self-import: tests AST-extract this function
    from backend.matching.track_alignment import strong_only_agrees

    def _agrees(c: Dict[str, Any]) -> bool:
        c_title = _s(c.get("title") or "").strip()
        c_artist = _s(c.get("artist") or "").strip()
        if not c_title:
            return False
        title_ok = _playlist_title_score(title, c_title) >= 0.78
        artist_ok = (not artist) or _playlist_artist_name_score(artist, c_artist) >= 0.72
        return title_ok and artist_ok

    def _verdict(hits: List[Dict[str, Any]]) -> str:
        tier = _acoustid_top_tier(hits)
        if not tier:
            return "unverified"
        agreeing = sum(1 for c in tier if _agrees(c))
        if agreeing == len(tier):
            return "confirmed"
        return "unverified" if agreeing else "mismatch"

    # A weakly sourced recording neither confirms nor contradicts on its own,
    # and never clears a mismatch the strong hits prove.
    return strong_only_agrees(_verdict, [c for c in (cands or []) if isinstance(c, dict)], "unverified",
                              blocks=lambda verdict: verdict == "mismatch")


def _acoustid_top_tier(cands: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """The hits that decide identity: recording-bearing hits at or above the
    canonical floor (ACOUSTID_MIN_SCORE) within 3 points of the best one --
    the same window backend.matching uses. [] when nothing clears the floor."""
    high = [c for c in (cands or []) if isinstance(c, dict) and _s(c.get("mb_trackid") or "").strip()
            and _hit_score(c) >= ACOUSTID_MIN_SCORE]
    if not high:
        return []
    top = max(_hit_score(c) for c in high)
    return [c for c in high if _hit_score(c) >= top - 3.0]


def _acoustid_confirmed_recording(cands: Optional[List[Dict[str, Any]]]) -> Optional[Dict[str, Any]]:
    """The single hit whose recording these candidates CONFIRM under the
    canonical rule (backend.matching.acoustid_evidence_from_hits: at or above
    the floor, no other recording within the ambiguity window), or None.
    MI-5/MI-6/MI-11: identity proofs use this, never "any top-5 hit"."""
    tier = _acoustid_top_tier(cands)
    if not tier:
        return None
    best = max(tier, key=_hit_score)
    rid = _s(best.get("mb_trackid") or "").strip().lower()
    if acoustid_evidence_from_hits(cands, rid).status != AcoustIDStatus.CONFIRMED:
        return None
    return best


def _confirmed_recording_ids(cands: Any) -> List[str]:
    best = _acoustid_confirmed_recording(cands if isinstance(cands, list) else [])
    return [_s(best.get("mb_trackid")).strip().lower()] if best else []


def _acoustid_fingerprint_ids(file_path: str, limit: int = 5) -> List[str]:
    """The MusicBrainz recording ID AcoustID CONFIRMS for a file, as a
    0- or 1-element list (MI-5).

    Empty when fpcalc is unavailable, the lookup fails, the file has no
    fingerprint, every hit is below the canonical score floor, or two
    recordings sit in the ambiguity window -- i.e. "no proof", never
    "proof of a different recording". ``limit`` is kept for call-site
    compatibility only.
    """
    if not file_path:
        return []
    try:
        cands = _acoustid_lookup_cached(file_path)
    except Exception:
        return []
    from backend.acoustid_service import _confirmed_recording_ids  # self-import: tests AST-extract this function
    return _confirmed_recording_ids(cands)


def _acoustid_cached_fingerprint_ids(file_path: str, limit: int = 5) -> Optional[List[str]]:
    """Recording IDs from the AcoustID file cache only -- never fingerprints
    or calls the AcoustID API. None when this exact file (path, size, mtime)
    has no cache entry, so read-only inventories can report "not cached"
    instead of spending API calls."""
    path, cache_key = _audio_cache_file_identity(file_path)
    if not path or not cache_key:
        return None
    cache_path = _ACOUSTID_FILE_CACHE_DIR / cache_key[:2] / f"{cache_key}.json"
    try:
        cands = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(cands, dict):  # v2 cache: {"data","duration"} (ADR-0007 slot tier); legacy bare list still read
        cands = cands.get("data") or []
    # MI-5: same confirmed-only rule as _acoustid_fingerprint_ids.
    from backend.acoustid_service import _confirmed_recording_ids  # self-import: tests AST-extract this function
    return _confirmed_recording_ids(cands)


def _acoustid_fingerprint_match(source_path: str, lib_path: str) -> Tuple[str, List[str], List[str]]:
    """Fingerprint-verify that two audio files are the same recording via AcoustID.

    Returns (shared_mb_trackid, source_recording_ids, lib_recording_ids).
    Each ID list holds only the recording AcoustID CONFIRMS for that file
    (_acoustid_fingerprint_ids, MI-5), so:
      shared set           -> both files confirm the same recording;
      both lists non-empty -> each file confirms a *different* recording
                              (callers treat that as "verified not a
                              duplicate", not "unknown");
      either list empty    -> no proof either way (weak, ambiguous or
                              unavailable fingerprint).
    """
    src_ids = _acoustid_fingerprint_ids(source_path)
    if not src_ids:
        return "", [], []
    lib_ids = _acoustid_fingerprint_ids(lib_path)
    for rid in src_ids:
        if rid in lib_ids:
            return rid, src_ids, lib_ids
    return "", src_ids, lib_ids


def _acoustid_hits_or_none(file_path: str) -> Optional[List[Dict[str, Any]]]:
    """AcoustID hits for a file, or None when no real answer was obtained
    (outage, throttle, missing file). [] means "looked up, no result"."""
    if not file_path or not Path(file_path).is_file():
        return None
    try:
        result = _acoustid_lookup_cached_outcome(file_path)
    except Exception:
        return None
    if result.outcome not in (ProviderOutcome.CONFIRMED, ProviderOutcome.NO_RESULT):
        return None
    return list(result.data or [])


def same_recording_proof(drop_path: str, keep_path: str, expected_recording_id: str = "") -> Dict[str, Any]:
    """Positive same-recording proof for two files (MI-3 containment).

    Both files must have a real AcoustID answer and BOTH must classify as
    CONFIRMED (acoustid_evidence_from_hits) for one recording: the keeper's
    embedded Recording ID when given, else the keeper's top hit. Anything
    else -- unavailable, no result, ambiguous, conflict -- is not proof.
    Returns {"proven": bool, "recording_id", "reason", "drop_status", "keep_status"}."""
    from backend.matching import acoustid_evidence_from_hits
    keep_hits = _acoustid_hits_or_none(keep_path)
    drop_hits = _acoustid_hits_or_none(drop_path)
    if keep_hits is None or drop_hits is None:
        return {"proven": False, "recording_id": "", "reason": "fingerprint_unavailable",
                "drop_status": "unavailable" if drop_hits is None else "", "keep_status":
                "unavailable" if keep_hits is None else ""}
    target = _s(expected_recording_id).strip().lower()
    if not target:
        scored = sorted(((_s(h.get("mb_trackid") or h.get("recording_id") or "").strip().lower(),
                          float(h.get("score") or 0)) for h in keep_hits), key=lambda r: -r[1])
        target = next((rid for rid, _ in scored if rid), "")
    if not target:
        return {"proven": False, "recording_id": "", "reason": "no_recording_for_keeper",
                "drop_status": "", "keep_status": "no_result"}
    keep_ev = acoustid_evidence_from_hits(keep_hits, target)
    drop_ev = acoustid_evidence_from_hits(drop_hits, target)
    proven = keep_ev.status == AcoustIDStatus.CONFIRMED and drop_ev.status == AcoustIDStatus.CONFIRMED
    return {"proven": proven, "recording_id": target if proven else "",
            "reason": "" if proven else "not_both_confirmed_for_one_recording",
            "drop_status": _s(getattr(drop_ev.status, "value", drop_ev.status)),
            "keep_status": _s(getattr(keep_ev.status, "value", keep_ev.status))}


_RAW_FP_CACHE_DIR = METADATA_CACHE_ROOT / "fingerprint_raw"


def _fpcalc_raw(file_path: str) -> ProviderResult:
    """``fpcalc -raw -json`` for one file, with the same typed outcomes as
    helpers_mb.acoustid_lookup_outcome's fpcalc step. Local only, no network.
    ponytail: mirrors that step rather than sharing it (helpers_mb is being
    edited elsewhere); extract one runner once that work lands."""
    import shutil, subprocess
    fpcalc = shutil.which("fpcalc") or "/usr/bin/fpcalc"
    if not Path(fpcalc).exists():
        return ProviderResult("fpcalc", ProviderOutcome.UNAVAILABLE, data=[], message="fpcalc is not installed")
    try:
        r = subprocess.run([fpcalc, "-raw", "-json", file_path], capture_output=True, text=True, timeout=30)
        if r.returncode in (126, 127) and not r.stdout.strip():
            return ProviderResult("fpcalc", ProviderOutcome.UNAVAILABLE, data=[], message="fpcalc could not be run")
        # fpcalc may exit non-zero yet print a valid fingerprint (QA 0.4.0 B2): trust the JSON.
        fp_data = json.loads(r.stdout) if r.stdout.strip() else {}
    except subprocess.TimeoutExpired:
        return ProviderResult("fpcalc", ProviderOutcome.TRANSIENT_ERROR, data=[], message="fpcalc timed out",
                              evidence={"fingerprintable": False})
    except OSError:
        return ProviderResult("fpcalc", ProviderOutcome.UNAVAILABLE, data=[], message="fpcalc could not be run")
    except ValueError:
        fp_data = {}
    fp = fp_data.get("fingerprint") if isinstance(fp_data, dict) else None
    if not isinstance(fp, list) or not fp or not all(isinstance(v, int) and not isinstance(v, bool) for v in fp):
        return ProviderResult("fpcalc", ProviderOutcome.UNAVAILABLE, data=[],
                              message="audio could not be fingerprinted", evidence={"fingerprintable": False})
    return ProviderResult("fpcalc", ProviderOutcome.CONFIRMED, data=fp)


def raw_fingerprint_outcome(file_path: str) -> ProviderResult:
    """Raw Chromaprint fingerprint for one file, cached on disk by resolved
    path + size + mtime_ns (same key as the AcoustID file cache). Only a real
    fingerprint is cached; a missing/failed fpcalc is returned, not cached,
    and a corrupt cache entry is ignored and recomputed."""
    path, cache_key = _audio_cache_file_identity(file_path)
    if not path or not cache_key:
        return ProviderResult("fpcalc", ProviderOutcome.NO_RESULT, data=[], message="file not readable")
    cache_path = _RAW_FP_CACHE_DIR / cache_key[:2] / f"{cache_key}.json"
    try:
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        if (isinstance(cached, list) and cached
                and all(isinstance(v, int) and not isinstance(v, bool) for v in cached)):
            return ProviderResult("fpcalc", ProviderOutcome.CONFIRMED, data=cached, from_cache=True, attempts=0)
    except (OSError, ValueError):
        pass
    result = _fpcalc_raw(str(path))
    if result.outcome == ProviderOutcome.CONFIRMED:
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(result.data), encoding="utf-8")
        except OSError:
            pass
    return result


def local_audio_match(path_a: str, path_b: str) -> Dict[str, Any]:
    """Local fingerprint evidence for ONE pair of files: ``same_audio``,
    ``different_audio`` or ``inconclusive`` (fpcalc missing/failing included).
    Supporting evidence for duplicate grouping only -- never an identity and
    never, alone, a licence to merge or delete (see same_recording_proof).
    Deliberately one pair per call so no request fingerprints a library."""
    from backend.matching.duplicate_identity import INCONCLUSIVE, compare_raw_fingerprints
    fps = [raw_fingerprint_outcome(p) for p in (path_a, path_b)]
    failed = [r for r in fps if r.outcome != ProviderOutcome.CONFIRMED]
    if failed:
        return {"verdict": INCONCLUSIVE, "reason": "fingerprint_unavailable", "message": failed[0].message}
    verdict, details = compare_raw_fingerprints(fps[0].data, fps[1].data)
    return {"verdict": verdict, **details}


def _acoustid_multi_file(
    audio_files: List[str], max_files: int = 5
) -> Dict[str, int]:
    """Fingerprint up to max_files representative tracks and aggregate release hit counts.

    Selects: first, middle, last, plus any files with weak/empty embedded tags.
    Returns {mb_albumid: hit_count} — how many fingerprinted files' confirmed
    recording appears on each MB release, suitable for populating acoustid_release_hits on candidates.
    """
    if not audio_files:
        return {}

    paths = audio_files
    n = len(paths)
    candidates_set: List[str] = []
    seen: set = set()

    def _add(p: str) -> None:
        if p not in seen:
            seen.add(p)
            candidates_set.append(p)

    _add(paths[0])
    if n > 1:
        _add(paths[n // 2])
    if n > 2:
        _add(paths[-1])

    if len(candidates_set) < max_files:
        for p in paths:
            if p in seen:
                continue
            try:
                tags = _read_file_media_tags(p)
                if not (tags.get("title", "") or "").strip() or not (tags.get("artist", "") or "").strip():
                    _add(p)
                    if len(candidates_set) >= max_files:
                        break
            except Exception:
                pass

    release_hits: Dict[str, int] = {}
    for p in candidates_set[:max_files]:
        # Only the recording AcoustID CONFIRMS for the file (MI-5), and each
        # release once per file: a hit count is a count of files. A weak,
        # low-score or ambiguous hit neither supports nor contradicts a release.
        best = _acoustid_confirmed_recording(_acoustid_lookup_cached(p))
        for mb_albumid in set((best or {}).get("mb_albumids") or []):
            if mb_albumid:
                release_hits[mb_albumid] = release_hits.get(mb_albumid, 0) + 1
    return release_hits


# Patterns that should never appear in albumartist
# SEC-5 (ReDoS): only the whitespace-free core is a regex; the leading
# whitespace run and the trailing ``.*`` of the original
# ``\s*CORE.*`` pattern are applied by split_ws_led in linear time.
# #780: a credit token must be a standalone word that introduces a guest, so
# it is anchored on BOTH sides -- leading whitespace via split_ws_led(need_ws)
# and a following space via ``(?=\s)`` -- never an "ft"/"feat" substring inside
# a word (Daft Punk, Theft, Kraftwerk) or a trailing bare word (Great Feat).
# The lookahead is a single zero-width ``\s`` (not a quantifier), so it stays
# linear. ``\.?`` is outside the ``\b``-free alternation so "feat." still works.
# #784: bare "with" is an ordinary English word, not credit jargon like
# feat/ft. A capitalised bare "With" is part of a name ("Sleeping With Sirens"),
# so only a *lowercase* bare "with" (``(?-i:with)``) is a credit separator;
# feat/ft stay case-insensitive, and a *bracketed* "(with X)"/"[with X]" is an
# explicit credit marker and strips in any case. "with" as the last word never
# strips (the ``(?=\s)`` already requires a following token/guest).
_FEAT_RE = re.compile(
    r'(?:[\(\[]?(?:feat(?:uring)?|ft)|[\(\[]with|(?-i:with))\.?(?=\s)',
    re.IGNORECASE,
)
_ARTIST_SPLIT_CORE_RE = re.compile(
    r'(?:/|,|\+|\b(?:ft\.?|feat\.?|featuring|with|x|and)\b|&)\s+',
    re.IGNORECASE,
)


def _normalize_albumartist(s: str) -> str:
    """Normalize an albumartist field:
    1. Unicode punctuation → ASCII
    2. Strip 'feat. X' / 'ft. X' / 'featuring X' suffixes
    3. Strip comma-separated collaborators when there is no '&' in the name
       (e.g. 'Wiz Khalifa, Juicy J' → 'Wiz Khalifa')
       but keep legitimate band names like 'Earth, Wind & Fire',
       'Bob Marley & The Wailers', 'Pete Rock & C.L. Smooth'.
    """
    # SEC-5 (ReDoS): cap free text before the regexes; real names are far shorter.
    s = _normalize_name(s)[:1024]
    # Strip feat./ft./featuring suffix
    s = ''.join(split_ws_led(s, _FEAT_RE, need_ws=True, to_eol=True)).strip().rstrip(',').strip()
    # Strip comma-listed collaborators (only when no '&' present — avoids
    # breaking "Earth, Wind & Fire" or "Crosby, Stills, Nash & Young")
    if ',' in s and '&' not in s:
        s = s.split(',')[0].strip()
    return s


# ── Dedup scan ────────────────────────────────────────────────────────────────

AUDIO_EXTS = {".mp3", ".flac", ".m4a", ".ogg", ".wav", ".aac", ".opus", ".wma", ".ape", ".alac"}


def _album_track_norm(value: str) -> str:
    try:
        return normalize_track_title_for_matching(value)
    except NameError:
        from backend.matching import normalize_track_title_for_matching as _fallback_norm
        return _fallback_norm(value)


def _album_item_abs_path(raw_path: str) -> str:
    p = _s(raw_path).strip()
    if p and not p.startswith("/"):
        p = str(MUSIC_ROOT / p)
    return p


def _album_track_fingerprint_check(item: Dict[str, Any],
                                   mb_tracks: List[Dict[str, Any]],
                                   lookup: Optional[Any] = None) -> Dict[str, Any]:
    """Fingerprint-check one library item against a candidate MB tracklist.

    ARCH-002 Part 7: `status` is a canonical `AcoustIDStatus` value, not an
    independent vocabulary -- callers that used to compare against the
    legacy strings ("missing"/"none"/"match"/"mismatch"/"unclear") now
    compare against `AcoustIDStatus` members (a `str` subclass, so either
    the enum member or its plain `.value` string works). The decision logic
    itself is unchanged from before this migration -- only the returned
    vocabulary changed, verified against every one of this function's five
    production callers before the rename:
      "missing"  (no readable local file)         -> UNAVAILABLE
      "none"     (fingerprinted, zero candidates)  -> NO_RESULT
      "match"    (a candidate's MBID is in mb_tracks) -> CONFIRMED
      "mismatch" (confident candidate, no title match) -> CONFLICT
      "unclear"  (weak/uncertain candidate)        -> AMBIGUOUS
    A lookup with no answer returns acoustid_failure_status() instead
    (not_configured / auth_failed / lookup_failed), never NO_RESULT.
    ``lookup`` (path -> ProviderResult) replaces the cached AcoustID lookup,
    so a caller checking one file against several tracklists asks once.
    """
    path = _album_item_abs_path(item.get("path", ""))
    if not path or not Path(path).exists():
        return {"status": AcoustIDStatus.UNAVAILABLE.value, "path": path}
    from backend.acoustid_service import acoustid_failure_status  # self-import: tests AST-extract this function
    lookup = (lookup or _acoustid_lookup_cached_outcome)(path)
    failure = acoustid_failure_status(lookup)
    if failure:
        # Not checked is not "no recording" (D5): never NO_RESULT.
        return {"status": failure, "path": path}
    cands = list(lookup.data or [])
    if not cands:
        return {"status": AcoustIDStatus.NO_RESULT.value}

    # MI-6: only a recording AcoustID CONFIRMS (canonical floor, no rival
    # recording in the ambiguity window) can confirm or contradict the
    # tracklist; weak or tied hits are AMBIGUOUS.
    mb_ids = {_s(t.get("mb_trackid")).strip().lower() for t in mb_tracks if t.get("mb_trackid")}
    from backend.acoustid_service import _acoustid_confirmed_recording  # self-import: tests AST-extract this function
    confirmed = _acoustid_confirmed_recording(cands)
    if confirmed is not None and _s(confirmed.get("mb_trackid")).strip().lower() in mb_ids:
        return {"status": AcoustIDStatus.CONFIRMED.value, "candidate": confirmed}

    from difflib import SequenceMatcher
    best_cand = confirmed or cands[0]
    cand_title = _album_track_norm(best_cand.get("title", ""))
    best_title_score = max(
        (SequenceMatcher(None, cand_title, t.get("title_norm", "")).ratio()
         for t in mb_tracks if cand_title and t.get("title_norm")),
        default=0.0,
    )
    if confirmed is not None and best_title_score < 0.72:
        return {
            "status": AcoustIDStatus.CONFLICT.value,
            "candidate": best_cand,
            "best_title_score": round(best_title_score, 3),
        }
    return {
        "status": AcoustIDStatus.AMBIGUOUS.value,
        "candidate": best_cand,
        "best_title_score": round(best_title_score, 3),
    }


def _artist_folder_fingerprint_confirms(folder: Path, canonical_name: str, sample_limit: int = 3) -> Optional[bool]:
    """Sample audio files under `folder` and AcoustID-verify they belong to `canonical_name`.

    Only a recording AcoustID CONFIRMS for a file counts (MI-11: canonical
    score floor, no rival recording in the ambiguity window). Returns True
    when at least one sampled file confirms a recording by a matching artist
    and none confirms a different artist; False when any sampled file
    confirms a different artist (merge would commingle two catalogs); None
    when no sampled file produced a confirmed recording (unverified --
    callers must not treat that as confirmation).
    """
    if not canonical_name:
        return None
    sample_paths: List[Path] = []
    try:
        for p in folder.rglob("*"):
            if p.is_file() and p.suffix.lower() in AUDIO_EXTS:
                sample_paths.append(p)
                if len(sample_paths) >= sample_limit:
                    break
    except Exception:
        return None
    if not sample_paths:
        return None

    from backend.acoustid_service import _acoustid_confirmed_recording  # self-import: tests AST-extract this function
    agreed = False
    for p in sample_paths:
        try:
            cands = _acoustid_lookup_cached(str(p))
        except Exception:
            continue
        confirmed = _acoustid_confirmed_recording(cands)
        c_artist = _s((confirmed or {}).get("artist") or "").strip()
        if not c_artist:
            continue
        if _playlist_artist_name_score(canonical_name, c_artist) < 0.72:
            return False
        agreed = True
    return True if agreed else None


def _playlist_title_variants(value):
    raw = _normalize_name(_s(value))
    variants = {raw}
    # SEC-002 CodeQL repository-wide closure finding (py/polynomial-redos):
    # an unbounded [^)\]]+ between two literal delimiters, scanned via an
    # unanchored re.sub(), is quadratic in input length for adversarial
    # text with no closing bracket (empirically confirmed: ~4.5s at a
    # 16,000-character input). Bounded to 100 chars -- no legitimate
    # parenthetical annotation in a track/album title is remotely that
    # long -- which measured linear-time for the same adversarial input.
    # SEC-002 CodeQL PR-scoped re-check (post-Wave-27 rebase, GitHub alert
    # #1029): the {1,100} content bound alone was insufficient -- the
    # *leading* \s* was still unbounded, and an unanchored re.sub() retried
    # at every offset of a long whitespace run (before a single unclosed
    # bracket) is quadratic regardless of the content bound (empirically
    # confirmed: ~5.4s at a 32,000-character adversarial "long whitespace
    # run + one bracket" input -- a materially different adversarial shape
    # than the "many small brackets" one originally tested, which this
    # bound alone did not cover). Bounding the leading whitespace too
    # (realistic titles never have more than a handful of separator
    # spaces) measured linear time against both adversarial shapes.
    variants.add(re.sub(r"\s{0,20}[\(\[][^\)\]]{1,100}[\)\]]\s{0,20}", " ", raw))
    variants.add(re.sub(r"\b(?:ft\.?|feat\.?|featuring)\b.+$", " ", raw, flags=re.I))
    variants.add(re.sub(r"\b(?:unreleased)\b", " ", raw, flags=re.I))
    variants.add(re.sub(
        r"\b(?:album|single|radio|main|clean|explicit|remaster(?:ed)?|version|edit)\b",
        " ",
        raw,
        flags=re.I,
    ))
    variants.add(re.sub(r"\s+", " ", raw).strip())
    return [_norm(v) for v in variants if _norm(v)]


def _playlist_token_score(left, right):
    left_words = set((left or "").split())
    right_words = set((right or "").split())
    if not left_words or not right_words:
        return 0.0
    overlap = len(left_words & right_words)
    return (2.0 * overlap) / (len(left_words) + len(right_words))


def _playlist_title_score(query_title, item_title):
    query_variants = _playlist_title_variants(query_title)
    item_variants = _playlist_title_variants(item_title)
    best = 0.0
    for qv in query_variants:
        for iv in item_variants:
            seq = difflib.SequenceMatcher(None, qv, iv).ratio()
            tok = _playlist_token_score(qv, iv)
            if qv == iv:
                score = 1.0
            elif len(qv) <= 4 or len(iv) <= 4:
                # Short titles like "B.E.D." must be exact after normalization.
                score = seq if seq >= 0.96 else min(seq, tok)
            elif seq >= 0.88:
                score = seq
            else:
                score = min(seq, tok)
            best = max(best, score)
    return best


_PLAYLIST_ARTIST_CHANNEL_NOISE_RE = re.compile(
    r"\b(?:canal\s+oficial|official\s+channel|oficial|official)\b",
    re.IGNORECASE,
)


def _playlist_strip_artist_channel_noise(value: str) -> str:
    """Strip YouTube-channel-branding noise ("[Canal Oficial]", "Oficial",
    trailing brackets) that commonly rides along with an artist name scraped
    from a video/channel title but isn't part of the actual artist name —
    left in, it silently drags down artist-match scores against a real
    downloaded file's tags/filename, which don't carry that branding."""
    text = _s(value)
    # SEC-002 CodeQL repository-wide closure finding (py/polynomial-redos):
    # same unbounded-content-between-delimiters shape as
    # _playlist_title_variants() above -- bounded for the same reason.
    # SEC-002 CodeQL PR-scoped re-check (post-Wave-27 rebase, GitHub alert
    # #1030): see the identical note on _playlist_title_variants() above --
    # the leading \s* was still unbounded and still quadratic for a long
    # whitespace run before a single unclosed bracket. Bounded it too.
    text = re.sub(r"\s{0,20}\[[^\]]{0,100}\]\s{0,20}$", "", text).strip()
    text = _PLAYLIST_ARTIST_CHANNEL_NOISE_RE.sub("", text)
    return " ".join(text.split()).strip(" -_/")


def _playlist_artist_name_variants(value):
    raw = _s(value).strip()
    if not raw:
        return []
    variants: List[str] = []

    def add(text):
        text = _s(text).strip(" -_/")
        if text and _norm(text) not in {_norm(v) for v in variants}:
            variants.append(text)

    # SEC-002 CodeQL repository-wide closure finding (py/polynomial-redos):
    # same unbounded-content-between-delimiters shape as
    # _playlist_title_variants() above -- bounded for the same reason.
    # SEC-002 CodeQL PR-scoped re-check (post-Wave-27 rebase, GitHub alert
    # #1031): see the identical note on _playlist_title_variants() above --
    # the leading \s* was still unbounded and still quadratic for a long
    # whitespace run before a single unclosed bracket. Bounded it too.
    cleaned = re.sub(r"\s{0,20}\([^)]{0,100}\)\s{0,20}$", "", raw).strip()
    add(raw)
    add(cleaned)
    add(_playlist_strip_artist_channel_noise(raw))
    add(_playlist_strip_artist_channel_noise(cleaned))
    for part in split_ws_led(cleaned[:1024], _ARTIST_SPLIT_CORE_RE):
        add(part)
        add(_playlist_strip_artist_channel_noise(part))
    return variants


def _playlist_artist_name_pair_score(query_artist, candidate_artist):
    # #468 F6: delegate to the shared containment-aware scorer so a strict-subset
    # artist ("Drake" vs "Drake Bell") can no longer flat-score 0.92 here and
    # leak back through _playlist_artist_name_score into the playlist match gate.
    query_norm = _norm(_normalize_albumartist(_s(query_artist)))
    cand_norm = _norm(_normalize_albumartist(_s(candidate_artist)))
    return artist_pair_similarity(query_norm, cand_norm)


def _playlist_artist_name_score(query_artist, candidate_artist):
    query_variants = _playlist_artist_name_variants(query_artist) or [_s(query_artist).strip()]
    candidate_variants = _playlist_artist_name_variants(candidate_artist) or [_s(candidate_artist).strip()]
    best = 0.0
    for query_variant in query_variants:
        for candidate_variant in candidate_variants:
            best = max(
                best,
                _playlist_artist_name_pair_score(query_variant, candidate_variant),
            )
    return best
