from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence
import hashlib
import json
import math
import re

try:
    from matching import (
        ActionScope,
        IdentityProof,
        MatchPolicy,
        AcoustIDStatus,
        acoustid_evidence_from_claims,
        acoustid_evidence_from_hits,
        evaluate_recording_candidate,
        evaluate_release_group_candidate,
        normalize_track_title_for_matching,
        similarity as _canonical_similarity,
    )
except ImportError:
    from backend.matching import (
        ActionScope,
        IdentityProof,
        MatchPolicy,
        AcoustIDStatus,
        acoustid_evidence_from_claims,
        acoustid_evidence_from_hits,
        evaluate_recording_candidate,
        evaluate_release_group_candidate,
        normalize_track_title_for_matching,
        similarity as _canonical_similarity,
    )

#: build_album_matching_decision's historical semantics: identity
#: established for a partial album (only the local tracks actually
#: present) is enough to authorize attaching/acting on those tracks --
#: it has never required the whole release to exist locally. That is
#: exactly ActionScope.VERIFIED_SUBSET.
_ALBUM_DECISION_POLICY = MatchPolicy(scope=ActionScope.VERIFIED_SUBSET)


SimilarityFn = Callable[[str, str], float]

_MB_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

# Real field names produced by app.py's _score_track_ai_candidate(). Nothing
# outside this set is ever copied into browser-visible JSON, regardless of
# what a caller stuffs into candidate["_match_score"].
_ALLOWED_SCORE_FIELDS = {
    "title_score",
    "artist_score",
    "album_score",
    "year_score",
    "mb_score",
    "acoustid_bonus",
    "total",
    "source",
}
_ALLOWED_SCORE_STRING_FIELDS = {"source"}


def _s(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8", errors="replace").strip()
        except Exception:
            return ""
    return str(value).strip()


def _uuid(value: Any) -> str:
    text = _s(value).strip().lower()
    return text if _MB_UUID_RE.match(text) else ""


def _year(value: Any) -> str:
    match = re.match(r"^((?:19|20)\d{2})", _s(value))
    return match.group(1) if match else ""


def _finite_number(value: Any) -> Optional[float]:
    """Reject NaN/Infinity/non-numeric input so it can never reach JSON."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except Exception:
        return None
    if not math.isfinite(number):
        return None
    return number


def _number(value: Any) -> Optional[float]:
    return _finite_number(value)


def _duration_seconds(value: Any) -> Optional[float]:
    number = _finite_number(value)
    if number is not None and number > 0:
        return number / 1000.0 if number > 10000 else number
    text = _s(value)
    if not text:
        return None
    try:
        parts = [float(part) for part in text.split(":")]
    except Exception:
        return None
    if any(not math.isfinite(part) for part in parts):
        return None
    if len(parts) == 2:
        return parts[0] * 60.0 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600.0 + parts[1] * 60.0 + parts[2]
    return None


def _norm(value: str) -> str:
    return normalize_track_title_for_matching(value)


def _similarity(left: str, right: str) -> float:
    return _canonical_similarity(left, right)


def _status(score: float, strong: float = 0.82, fuzzy: float = 0.68) -> str:
    if score >= strong:
        return "yes"
    if score >= fuzzy:
        return "fuzzy"
    return "no"


def _int_or_none(value: Any) -> Optional[int]:
    text = _s(value)
    if not text:
        return None
    try:
        return int(text)
    except Exception:
        return None


def _safe_plain_text(value: Any, *, max_length: int = 256) -> str:
    """Strict plain-text sanitizer for externally sourced release fields.

    Only a real `str` is ever accepted -- mappings, lists, tuples, sets,
    bytes, numbers, booleans, and custom objects are dropped outright.
    Never calls str()/repr() on a rejected value, so a malformed object can
    never reach browser-visible JSON as its stringified or repr'd form.
    """
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text:
        return ""
    return text[:max_length]


# Practical, conservative bounds per release numeric field. Zero fails
# closed for all four -- no producer in this codebase legitimately emits a
# zero medium/track position, track count, or duration.
_MIN_MEDIUM_POSITION = 1
_MAX_MEDIUM_POSITION = 999
_MIN_TRACK_POSITION = 1
_MAX_TRACK_POSITION = 100_000
_MIN_TRACK_COUNT = 1
_MAX_TRACK_COUNT = 100_000
_MIN_DURATION_MS = 1
_MAX_DURATION_MS = 86_400_000  # 24 hours: generous bound for one audio track


def _safe_release_int(value: Any, *, minimum: int, maximum: int) -> Optional[int]:
    """Strict, field-bounded integer sanitizer for externally sourced
    release fields.

    Accepts only plain ints, finite integer-valued floats, and clean
    digit-only strings (optionally signed). Never calls str()/repr() on a
    rejected value -- mappings, lists, booleans, NaN/Infinity, and custom
    objects fail closed to None without ever being stringified. A value
    parsed outside [minimum, maximum] is also rejected to None; it is never
    clamped to the nearest bound.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        parsed = int(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text or not re.match(r"^-?\d+$", text):
            return None
        try:
            parsed = int(text)
        except Exception:
            return None
    else:
        return None
    if parsed < minimum or parsed > maximum:
        return None
    return parsed


def _round_score(value: Any) -> float:
    number = _finite_number(value)
    if number is None:
        return 0.0
    return round(max(0.0, min(1.0, number)), 3)


def _normalized_raw_score(candidate: Mapping[str, Any]) -> float:
    """Normalize candidate['score'] to 0..1. Callers decide whether this raw
    figure is allowed to mean anything -- see the fingerprint-provenance
    gating in build_recording_matching_decision. Never treat this alone as
    fingerprint evidence."""
    number = _finite_number(candidate.get("score"))
    if number is None:
        return 0.0
    return _round_score(number / 100.0 if number > 1 else number)


def _sanitize_score_breakdown(raw: Any) -> Dict[str, Any]:
    """Allowlist-only copy of candidate['_match_score']. Unknown keys
    (secrets, provider payloads, headers, nested objects) are dropped."""
    if not isinstance(raw, Mapping):
        return {}
    out: Dict[str, Any] = {}
    for key in _ALLOWED_SCORE_FIELDS:
        if key not in raw:
            continue
        value = raw[key]
        if key in _ALLOWED_SCORE_STRING_FIELDS:
            text = _s(value)
            if text and len(text) <= 32 and re.match(r"^[a-zA-Z0-9_.\-]+$", text):
                out[key] = text
            continue
        number = _finite_number(value)
        if number is not None:
            out[key] = round(number, 6)
    return out


def _safe_string_list(value: Any, *, max_items: int = 12, max_length: int = 80) -> List[str]:
    """Allow only bounded, deduplicated scalar strings. Mappings, lists,
    bytes, numbers, and any other nested/non-string entry are dropped
    entirely rather than coerced."""
    if not isinstance(value, (list, tuple)):
        return []
    out: List[str] = []
    seen = set()
    for item in value:
        if not isinstance(item, str):
            continue
        text = item.strip()[:max_length]
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
        if len(out) >= max_items:
            break
    return out


# Exact fields produced by app.py's _track_ai_release_match_score() -- the
# only real producer of release["local_match"]. Never a general "copy all
# scalar values" rule: unknown keys (secrets, provider payloads) are dropped.
_ALLOWED_LOCAL_MATCH_NUMERIC_FIELDS = {"album_score", "artist_score", "year_score", "total"}


def _safe_local_match(value: Any) -> Dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    out: Dict[str, Any] = {}
    for key in _ALLOWED_LOCAL_MATCH_NUMERIC_FIELDS:
        number = _finite_number(value.get(key))
        if number is not None:
            out[key] = round(number, 4)
    if isinstance(value.get("year_match"), bool):
        out["year_match"] = value["year_match"]
    if "year_delta" in value:
        year_delta = value.get("year_delta")
        if year_delta is None:
            out["year_delta"] = None
        else:
            number = _finite_number(year_delta)
            if number is not None:
                out["year_delta"] = int(number)
    return out


def _safe_release(release: Mapping[str, Any]) -> Dict[str, Any]:
    release_id = _uuid(release.get("mb_albumid") or release.get("release_id"))
    release_group_id = _uuid(release.get("mb_releasegroupid") or release.get("release_group_id"))
    title = _safe_plain_text(release.get("album") or release.get("title"))
    safe_date = _safe_plain_text(release.get("date"), max_length=32)
    safe_year_text = _safe_plain_text(release.get("year"), max_length=16)
    year = _year(safe_year_text or safe_date)
    medium_position = _safe_release_int(
        release.get("medium_position"), minimum=_MIN_MEDIUM_POSITION, maximum=_MAX_MEDIUM_POSITION
    )
    track_number = _safe_plain_text(release.get("track_number") or release.get("track"), max_length=16)
    track_count = _safe_release_int(
        release.get("track_count") or release.get("tracks"), minimum=_MIN_TRACK_COUNT, maximum=_MAX_TRACK_COUNT
    )
    duration_ms = _safe_release_int(
        release.get("duration_ms"), minimum=_MIN_DURATION_MS, maximum=_MAX_DURATION_MS
    )
    disc_text = _safe_plain_text(release.get("disc"), max_length=16)
    if not disc_text and medium_position:
        disc_text = str(medium_position)
    return {
        "release_id": release_id,
        "mb_albumid": release_id,
        "mb_url": f"https://musicbrainz.org/release/{release_id}" if release_id else "",
        "release_group_id": release_group_id,
        "mb_releasegroupid": release_group_id,
        "mb_releasegroupurl": (
            f"https://musicbrainz.org/release-group/{release_group_id}" if release_group_id else ""
        ),
        "title": title,
        "album": title,
        "artist": _safe_plain_text(release.get("artist") or release.get("release_artist")),
        "date": safe_date,
        "year": year,
        "country": _safe_plain_text(release.get("country"), max_length=64),
        "status": _safe_plain_text(release.get("status"), max_length=64),
        "label": _safe_plain_text(release.get("label")),
        "medium_format": _safe_plain_text(release.get("medium_format") or release.get("media_format"), max_length=64),
        "media_format": _safe_plain_text(release.get("medium_format") or release.get("media_format"), max_length=64),
        "medium_position": medium_position,
        "disc": disc_text,
        "track_number": track_number,
        "track": track_number,
        "track_position": _safe_release_int(
            release.get("track_position"), minimum=_MIN_TRACK_POSITION, maximum=_MAX_TRACK_POSITION
        ),
        "tracktotal": _safe_plain_text(release.get("tracktotal"), max_length=16),
        "tracks": track_count,
        "track_count": track_count,
        "duration_ms": duration_ms,
        "release_group_primary_type": _safe_plain_text(release.get("release_group_primary_type"), max_length=64),
        "release_group_secondary_types": _safe_string_list(release.get("release_group_secondary_types")),
        "local_match": _safe_local_match(release.get("local_match")),
    }


def _safe_linked_releases(releases: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    return [_safe_release(release) for release in releases if isinstance(release, Mapping)]


def _field(local: str, suggested: str, score: float) -> Dict[str, Any]:
    return {
        "status": _status(score),
        "score": round(score, 3),
        "local": local,
        "suggested": suggested,
    }


@dataclass(frozen=True)
class AiState:
    """AI provenance for a single enrichment call.

    ``state_known=False`` (the default) means the caller did not evaluate AI
    at this boundary -- e.g. Import Review enriches every AcoustID/MusicBrainz
    candidate *before* the AI request has even been sent. Serializing
    configured/attempted/available as False in that situation would assert a
    fact ("AI is not configured") that is not actually known and may be
    false. Only pass a real AiState when configured/attempted/available and
    the AI contribution are genuinely known at the call site.
    """

    state_known: bool = False
    configured: bool = False
    attempted: bool = False
    available: bool = False
    unavailability_reason: str = ""
    contribution: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        if not self.state_known:
            return {
                "state_known": False,
                "status": "not_evaluated_at_this_boundary",
                "configured": None,
                "attempted": None,
                "available": None,
                "unavailability_reason": "",
                "contribution": {},
            }
        contribution = self.contribution if isinstance(self.contribution, Mapping) else {}
        safe_contribution = {
            "candidate_index": contribution.get("candidate_index"),
            "mb_trackid": _uuid(contribution.get("mb_trackid")),
            "mb_albumid": _uuid(contribution.get("mb_albumid")),
            "mb_releasegroupid": _uuid(contribution.get("mb_releasegroupid")),
            "confidence": _s(contribution.get("confidence")),
            "reason": _s(contribution.get("reason")),
        }
        return {
            "state_known": True,
            "status": "evaluated",
            "configured": bool(self.configured),
            "attempted": bool(self.attempted),
            "available": bool(self.available),
            "unavailability_reason": _s(self.unavailability_reason),
            "contribution": {k: v for k, v in safe_contribution.items() if v not in (None, "")},
        }


@dataclass(frozen=True)
class MatchingDecision:
    input: Dict[str, Any]
    identity: Dict[str, Any]
    evidence: Dict[str, Any]
    ai: Dict[str, Any]
    decision: Dict[str, Any]
    candidate: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        rg_id = _s(self.identity.get("release_group_id") or self.identity.get("mb_releasegroupid") or "")
        rel_id = _s(self.identity.get("release_id") or self.identity.get("mb_albumid") or "")
        rec_id = _s(self.identity.get("recording_id") or self.identity.get("resolved_recording_id") or self.identity.get("mb_trackid") or "")
        art_id = _s(self.identity.get("artist_id") or self.identity.get("mb_albumartistid") or self.identity.get("mb_artistid") or "")

        conflicts = list(self.decision.get("conflicts") or [])
        warnings = list(self.decision.get("warnings") or [])
        confidence = float(self.decision.get("confidence_score") or self.decision.get("confidence") or 0.0)
        confidence_source = _s(self.decision.get("confidence_source") or "heuristic")

        identity_verified = bool(self.decision.get("identity_verified", False))
        review_required = bool(self.decision.get("review_required", True))
        action_allowed = bool(self.decision.get("action_allowed", False))
        reason_code = _s(self.decision.get("reason_code") or self.decision.get("safety_key") or "review_required")
        explanation = _s(self.decision.get("explanation") or self.decision.get("reason") or self.decision.get("eligibility_reason") or "")
        safety_key = _s(self.decision.get("safety_key") or "review")
        safety_result = _s(self.decision.get("safety_result") or "Needs review")

        return {
            # v3 (backward-readable): v2 fields are all still present and
            # unchanged; v3 only ADDS the separated req-7 `dimensions` and a
            # top-level `identity_proof`. Older readers keying on
            # action_allowed/safety_key keep working.
            "contract_version": 3,
            "release_group_id": rg_id,
            "release_id": rel_id,
            "recording_id": rec_id,
            "artist_id": art_id,
            "input": self.input,
            "identity": self.identity,
            "evidence": self.evidence,
            "ai": self.ai,
            "decision": self.decision,
            "conflicts": conflicts,
            "warnings": warnings,
            "confidence": confidence,
            "confidence_source": confidence_source,
            "identity_verified": identity_verified,
            "identity_proof": _s(self.decision.get("identity_proof") or ""),
            "review_required": review_required,
            "action_allowed": action_allowed,
            # #813: strictly weaker than action_allowed -- a human may confirm-
            # and-import this match, but it is never automatically imported.
            "manual_import_allowed": bool(self.decision.get("manual_import_allowed", False)),
            "reason_code": reason_code,
            "explanation": explanation,
            "safety_key": safety_key,
            "safety_result": safety_result,
            "dimensions": self.decision.get("dimensions") or {},
        }

    def to_review_recording_candidate(self) -> Dict[str, Any]:
        identity = self.identity
        decision = self.decision
        evidence = self.evidence
        recording = evidence.get("musicbrainz", {}).get("recording", {})
        release = evidence.get("musicbrainz", {}).get("selected_release", {})
        acoustid = evidence.get("acoustid", {})
        # Display continuity: show whatever recording ID the candidate
        # evaluated to even when identity is in conflict/unresolved -- the
        # *decision* fields (safety_key, conflicts, requires_confirmation)
        # are what prevent unsafe use, not hiding the ID.
        display_recording_id = _s(
            identity.get("resolved_recording_id")
            or identity.get("evaluated_candidate_recording_id")
            or next(iter(identity.get("recording_ids") or []), "")
        )
        release_id = _s(identity.get("release_id") or "")
        release_group_id = _s(identity.get("release_group_id") or "")
        source = _s(self.candidate.get("source") or self.candidate.get("match_method") or "mb")
        if source == "musicbrainz":
            source = "mb"
        confidence_score = decision.get("confidence_score")
        return {
            "candidate_index": self.candidate.get("candidate_index", -1),
            "candidate_type": "recording",
            "mb_trackid": display_recording_id,
            "mb_url": f"https://musicbrainz.org/recording/{display_recording_id}" if display_recording_id else "",
            "musicbrainz_url": f"https://musicbrainz.org/recording/{display_recording_id}" if display_recording_id else "",
            "title": _s(recording.get("title")),
            "artist": _s(recording.get("artist_credit")),
            "recording_title": _s(recording.get("title")),
            "recording_artist": _s(recording.get("artist_credit")),
            "album": _s(release.get("title")),
            "year": _s(release.get("year")),
            "release_title": _s(release.get("title")),
            "release_artist": _s(release.get("artist")),
            "release_date": _s(release.get("date")),
            "release_year": _s(release.get("year")),
            "country": _s(release.get("country")),
            "medium_format": _s(release.get("medium_format")),
            "track_number": _s(identity.get("track_number") or release.get("track_number")),
            "medium_position": identity.get("medium_position"),
            "duration": _s(self.candidate.get("duration")),
            "source": source,
            "match_method": source,
            "score": self.candidate.get("score") or 0,
            "match_total": confidence_score,
            "confidence": _s(decision.get("confidence_tier")),
            "confidence_score": confidence_score,
            "score_breakdown": evidence.get("score_breakdown", {}),
            "decision": decision,
            "conflicts": list(decision.get("conflicts") or []),
            "warnings": list(decision.get("warnings") or []),
            "review_required": bool(decision.get("review_required")),
            "action_eligibility": decision.get("action_eligibility") or {},
            "eligibility_reason": _s(decision.get("eligibility_reason") or ""),
            "recommended_action": _s(decision.get("recommended_action")),
            "requires_confirmation": bool(decision.get("requires_confirmation")),
            "safety_result": _s(decision.get("safety_result")),
            "safety_key": _s(decision.get("safety_key")),
            "reason": _s(decision.get("reason")),
            "acoustid_score": acoustid.get("score"),
            "mb_albumid": release_id,
            "release_id": release_id,
            "mb_albumids": list(self.candidate.get("mb_albumids") or ([] if not release_id else [release_id])),
            "mb_releasegroupid": release_group_id,
            "release_group_id": release_group_id,
            "mb_releasegroupurl": (
                f"https://musicbrainz.org/release-group/{release_group_id}" if release_group_id else ""
            ),
            "selected_release": release,
            "linked_releases": evidence.get("musicbrainz", {}).get("linked_releases", [])[:12],
            "same_recording_release_count": int(
                evidence.get("musicbrainz", {}).get("same_recording_release_count") or 0
            ),
            "matching_local_release_found": bool(
                evidence.get("release_group", {}).get("matching_local_release_found")
            ),
            "matching_contract": self.to_dict(),
        }


def build_recording_matching_decision(
    *,
    current: Mapping[str, Any],
    candidate: Mapping[str, Any],
    details: Optional[Mapping[str, Any]] = None,
    selected_release: Optional[Mapping[str, Any]] = None,
    linked_releases: Optional[Sequence[Mapping[str, Any]]] = None,
    ai_state: Optional[AiState] = None,
    similarity_fn: Optional[SimilarityFn] = None,
    acoustid_hits: Optional[Sequence[Mapping[str, Any]]] = None,
) -> MatchingDecision:
    """Serialize the canonical recording decision for Import Review.

    This function owns input sanitization, provenance collection, and the
    browser-facing contract shape only. Every final decision field
    (attach eligibility, safety key, confidence state, conflicts, review
    reasons, identity proof) comes from
    ``backend.matching.evaluate_recording_candidate`` -- there is no second
    decision tree here.

    ``acoustid_hits`` is the real AcoustID lookup result set for the local
    file (``None`` = no lookup / unavailable, ``[]`` = no result). When
    supplied it is authoritative over the per-candidate fingerprint claim
    fields, so a text-search candidate contradicted by the fingerprint is a
    hard conflict rather than "no result".
    """
    current = current if isinstance(current, Mapping) else {}
    candidate = candidate if isinstance(candidate, Mapping) else {}
    details = details if isinstance(details, Mapping) else {}
    # A generic `details` mapping must never itself be treated as a release
    # object -- `details` typically carries broader match context (recording
    # ID, AI contribution, source metadata, ...) whose top-level fields are
    # not release-shaped, even when some of their names happen to collide
    # (e.g. a top-level "album" describing the candidate track's own album
    # name, not a nested selected-release title). Only an explicit
    # selected_release argument or an explicit `selected_release`/
    # `details["selected_release"]` sub-object is ever consumed here.
    raw_selected_release = (
        selected_release
        if selected_release is not None
        else (candidate.get("selected_release") or details.get("selected_release") or {})
    )
    raw_linked_releases = (
        linked_releases
        if linked_releases is not None
        else (candidate.get("linked_releases") or details.get("linked_releases") or [])
    )
    if isinstance(raw_linked_releases, (str, bytes)) or not isinstance(raw_linked_releases, Sequence):
        raw_linked_releases = []
    similarity = similarity_fn or _similarity

    score_breakdown = _sanitize_score_breakdown(candidate.get("_match_score"))
    source = _s(candidate.get("source") or candidate.get("match_method") or score_breakdown.get("source") or "mb").lower()
    release = _safe_release(raw_selected_release if isinstance(raw_selected_release, Mapping) else {})
    safe_linked = _safe_linked_releases(raw_linked_releases)

    # ---- Recording ID provenance: every source collected independently ----
    candidate_recording_id = _uuid(candidate.get("mb_trackid"))
    details_recording_id = _uuid(details.get("recording_id"))
    existing_recording_id = _uuid(current.get("mb_trackid"))

    fingerprint_attempted = bool(candidate.get("fingerprint_attempted"))
    fingerprint_matched = bool(candidate.get("fingerprint_matched"))
    fingerprint_status = _s(
        candidate.get("fingerprint_status")
        or candidate.get("acoustid_status")
        or candidate.get("acoustid_verification")
    ).lower()
    # Never synthesized from candidate/details/local/AI Recording IDs -- only
    # the explicit AcoustID lookup result may populate this.
    acoustid_mapped_recording_id = _uuid(candidate.get("mapped_recording_id"))
    acoustid_id_value = _s(candidate.get("acoustid_id"))

    ai_state = ai_state if ai_state is not None else AiState()
    ai_payload = ai_state.to_dict()
    ai_recording_id = _uuid((ai_payload.get("contribution") or {}).get("mb_trackid"))

    deterministic_ids = {
        name: rid
        for name, rid in (("candidate", candidate_recording_id), ("musicbrainz_details", details_recording_id))
        if rid
    }
    distinct_deterministic = set(deterministic_ids.values())
    recording_id_source_conflict = len(distinct_deterministic) > 1
    resolved_recording_id = "" if recording_id_source_conflict else next(iter(distinct_deterministic), "")

    # ---- Release / release-group ID provenance: independent sources ----
    # A release list (AcoustID's is unordered) names a release only when it has one.
    _listed = {_uuid(r) for r in candidate.get("mb_albumids") or []} - {""}
    candidate_release_id = _uuid(candidate.get("mb_albumid") or (next(iter(_listed)) if len(_listed) == 1 else ""))
    details_release_id = _uuid(details.get("mb_albumid"))
    selected_release_id = _uuid(release.get("release_id"))
    candidate_rg_id = _uuid(candidate.get("mb_releasegroupid"))
    details_rg_id = _uuid(details.get("mb_releasegroupid"))
    selected_rg_id = _uuid(release.get("release_group_id"))

    rg_values = {v for v in (candidate_rg_id, details_rg_id, selected_rg_id) if v}
    release_group_source_conflict = len(rg_values) > 1
    release_group_id = "" if release_group_source_conflict else next(iter(rg_values), "")
    # Release IDs may legitimately differ across sources (same recording on
    # several editions) -- prefer the most specific (selected) value for
    # display, but expose every source untouched for provenance. Release ID
    # is edition evidence only; it never substitutes for release-group
    # identity (ARCH-009).
    release_id = selected_release_id or details_release_id or candidate_release_id

    linked_release_ids = {r.get("release_id") for r in safe_linked if r.get("release_id")}
    selected_release_not_linked = bool(
        selected_release_id and linked_release_ids and selected_release_id not in linked_release_ids
    )

    local_title = _s(current.get("title"))
    local_artist = _s(current.get("artist") or current.get("albumartist"))
    local_album_artist = _s(current.get("albumartist"))
    local_album = _s(current.get("album"))
    local_year = _year(current.get("year"))
    local_track = _int_or_none(current.get("track"))
    local_disc = _int_or_none(current.get("disc")) or 1
    local_duration = _duration_seconds(
        current.get("duration_seconds") or current.get("duration") or current.get("length")
    )
    recording_title = _s(details.get("recording_title") or candidate.get("recording_title") or candidate.get("title"))
    recording_artist = _s(
        details.get("recording_artist")
        or details.get("artist")
        or candidate.get("recording_artist")
        or release.get("artist")
        or candidate.get("artist")
    )
    release_title = _s(release.get("title") or details.get("album") or candidate.get("album"))
    release_year = _year(release.get("year") or release.get("date") or details.get("year") or candidate.get("year"))
    suggested_duration = _duration_seconds(
        release.get("duration_ms")
        or details.get("recording_length_ms")
        or candidate.get("duration_ms")
        or candidate.get("duration")
    )
    local_release_group_id = _uuid(current.get("mb_releasegroupid"))

    track_number = _s(release.get("track_number") or release.get("track"))
    # Prefer the dedicated, bounded numeric field; fall back to parsing the
    # display track_number string when no explicit position was supplied.
    # A malformed track_position is already None here -- _safe_release()
    # rejected it -- so position evidence stays "unknown" rather than
    # fabricating a conflict.
    suggested_track = release.get("track_position")
    if suggested_track is None:
        suggested_track = _int_or_none(track_number)

    # ---- AcoustID evidence: the real hit set when available, otherwise the
    # per-candidate claims classified as one coherent state.
    raw_normalized_score = _normalized_raw_score(candidate)
    if acoustid_hits is not None:
        acoustid = acoustid_evidence_from_hits(acoustid_hits, resolved_recording_id)
    else:
        acoustid = acoustid_evidence_from_claims(
            attempted=fingerprint_attempted,
            matched=fingerprint_matched,
            status=fingerprint_status,
            mapped_recording_id=acoustid_mapped_recording_id,
            score=raw_normalized_score,
            candidate_recording_id=resolved_recording_id,
        )
    fingerprint_state = "invalid_provenance" if acoustid.provenance_conflict else acoustid.provenance
    if fingerprint_state == "verified":
        acoustid_score = acoustid.score
        musicbrainz_search_score = 0.0
    elif source == "acoustid":
        # Claimed AcoustID origin without confirmed verification: never
        # treated as fingerprint evidence, and not repurposed as MB
        # relevance either -- the number's meaning is unconfirmed.
        acoustid_score = 0.0
        musicbrainz_search_score = 0.0
    else:
        acoustid_score = 0.0
        musicbrainz_search_score = raw_normalized_score
    heuristic_score = _round_score(score_breakdown.get("total"))

    canonical = evaluate_recording_candidate(
        {
            "title": local_title,
            "artist": local_artist,
            "albumartist": local_album_artist,
            "album": local_album,
            "year": local_year,
            "track": local_track,
            "duration_seconds": local_duration,
            "filename": _s(current.get("filename")),
            "recording_id": existing_recording_id,
            "release_group_id": local_release_group_id,
        },
        {
            "recording_id": resolved_recording_id,
            "title": recording_title,
            "artist": recording_artist,
            "release_title": release_title,
            "release_year": release_year,
            "duration_seconds": suggested_duration,
            "track_position": suggested_track,
            "release_group_id": release_group_id,
            "release_id": release_id,
        },
        acoustid=acoustid,
        recording_id_source_conflict=recording_id_source_conflict,
        release_group_source_conflict=release_group_source_conflict,
        selected_release_not_linked=selected_release_not_linked,
        ai_recording_id=ai_recording_id if resolved_recording_id else "",
        heuristic_score=heuristic_score,
        similarity_fn=similarity,
    )
    if ai_recording_id and not resolved_recording_id and candidate_recording_id and ai_recording_id != candidate_recording_id:
        canonical.warnings.append("ai_recording_conflict")
    if len(safe_linked) > 1:
        canonical.warnings.append("same_recording_on_multiple_releases")

    matching_local_release = bool(
        safe_linked
        and any(
            (similarity(local_album, _s(r.get("title"))) >= 0.78 if local_album else False)
            and (not local_year or _year(r.get("year") or r.get("date")) == local_year)
            for r in safe_linked
        )
    )

    missing: List[str] = []
    if not resolved_recording_id:
        missing.append("recording_id_missing")
    if not release_group_id:
        missing.append("release_group_id_missing")
    if not release_id:
        missing.append("release_id_missing")
    if not safe_linked:
        missing.append("linked_releases_missing")

    safety_key = canonical.safety_key
    attach_without_review = canonical.can_auto_attach()
    presentation = _RECORDING_SAFETY_PRESENTATION[safety_key]
    safety_result, confidence_tier, recommended_action = presentation
    if safety_key == "review" and canonical.review_reasons == ["release_group_id_missing"]:
        recommended_action = "Attach Recording ID only after review"
    elif safety_key == "review" and canonical.conflicts:
        recommended_action = "Confirm conflicts, then attach Recording ID"
    review_required = not attach_without_review
    requires_confirmation = review_required

    reason = _s(candidate.get("reason"))
    if not reason:
        if source == "acoustid" and fingerprint_matched:
            reason = "AcoustID fingerprint matched this recording; linked release context is ranked against local tags."
        elif source == "acoustid":
            reason = "AcoustID-labeled candidate without confirmed fingerprint verification."
        else:
            reason = "MusicBrainz recording search matched the local title and artist clues."
    if matching_local_release and len(safe_linked) > 1:
        suffix = "Same recording appears on multiple releases; local album/year evidence selected the best linked release."
        if suffix not in reason:
            reason = f"{reason} {suffix}".strip()

    input_payload = {
        "local_artist": local_artist,
        "local_album_artist": local_album_artist,
        "local_album": local_album,
        "local_title": local_title,
        "track_number": local_track,
        "disc_number": local_disc,
        "duration_seconds": local_duration,
        "filename": _s(current.get("filename")),
        "source_path": _s(current.get("source_path") or current.get("path")),
        "existing_identifiers": {
            "recording_id": existing_recording_id,
            "release_id": _uuid(current.get("mb_albumid")),
            "release_group_id": local_release_group_id,
        },
    }
    identity_payload = {
        "release_group_id": release_group_id,
        "release_id": release_id,
        "recording_ids": [resolved_recording_id] if resolved_recording_id else [],
        "resolved_recording_id": resolved_recording_id,
        "evaluated_candidate_recording_id": candidate_recording_id,
        "identity_proof": canonical.identity_proof.value,
        "recording_id_sources": {
            "candidate": candidate_recording_id,
            "musicbrainz_details": details_recording_id,
            "local_existing": existing_recording_id,
            "acoustid": acoustid_mapped_recording_id or acoustid.recording_id,
            "ai": ai_recording_id,
        },
        "recording_id_source_conflict": recording_id_source_conflict,
        "release_identity_sources": {
            "candidate_release_id": candidate_release_id,
            "details_release_id": details_release_id,
            "selected_release_id": selected_release_id,
            "candidate_release_group_id": candidate_rg_id,
            "details_release_group_id": details_rg_id,
            "selected_release_group_id": selected_rg_id,
        },
        "release_group_source_conflict": release_group_source_conflict,
        "selected_release_not_linked": selected_release_not_linked,
        "medium_position": release.get("medium_position"),
        "track_number": track_number,
    }
    musicbrainz_payload = {
        "recording": {
            "id": resolved_recording_id,
            "title": recording_title,
            "artist_credit": recording_artist,
            "url": f"https://musicbrainz.org/recording/{resolved_recording_id}" if resolved_recording_id else "",
        },
        "selected_release": {
            **release,
            "id": release_id,
            "url": f"https://musicbrainz.org/release/{release_id}" if release_id else "",
            "release_group_url": f"https://musicbrainz.org/release-group/{release_group_id}" if release_group_id else "",
        },
        "linked_releases": safe_linked,
        "same_recording_release_count": len(safe_linked),
    }
    duration_delta = canonical.duration_delta
    evidence_payload = {
        "musicbrainz": musicbrainz_payload,
        "acoustid": {
            "present": source == "acoustid",
            "fingerprint_attempted": fingerprint_attempted or acoustid.source == "hits" and acoustid.status != AcoustIDStatus.UNAVAILABLE,
            "fingerprint_matched": fingerprint_matched,
            "status": fingerprint_status or ("not_attempted" if not fingerprint_attempted else "no_result"),
            "canonical_status": acoustid.status.value,
            "provenance_state": fingerprint_state,
            "score": acoustid_score,
            "acoustid_id": acoustid_id_value,
            "mapped_recording_id": acoustid_mapped_recording_id,
            "evidence_recording_id": acoustid.recording_id,
        },
        "tracklist": {
            "medium_position": release.get("medium_position"),
            "track_number": track_number,
            "position_match": canonical.position_status,
            "track_count_agreement": bool(candidate.get("track_count_agreement")),
        },
        "duration": {
            "local_seconds": local_duration,
            "suggested_seconds": suggested_duration,
            "status": canonical.duration_status,
            "delta_seconds": round(duration_delta, 1) if duration_delta is not None else None,
        },
        "filename_and_tags": {
            "filename": _s(current.get("filename")),
            "filename_title_score": round(canonical.filename_score, 3),
            "title": local_title,
            "artist": local_artist,
            "album": local_album,
            "year": local_year,
        },
        "release_group": {
            "local_release_group_id": local_release_group_id,
            "candidate_release_group_id": release_group_id,
            "matching_local_release_found": matching_local_release,
        },
        "score_breakdown": score_breakdown,
        "missing": missing,
    }
    decision_payload = {
        "title_match": _field(local_title, recording_title, canonical.title_score),
        "artist_match": _field(local_artist, recording_artist, canonical.artist_score),
        "album_match": _field(local_album, release_title, canonical.album_score),
        "year_match": {"status": canonical.year_status, "local": local_year, "suggested": release_year},
        "duration_match": {
            "status": canonical.duration_status,
            "delta_seconds": round(duration_delta, 1) if duration_delta is not None else None,
        },
        "release_group_match": {
            "status": canonical.release_group_status,
            "local": local_release_group_id,
            "suggested": release_group_id,
        },
        "position_match": {"status": canonical.position_status, "local": local_track, "suggested": suggested_track},
        "acoustid_score": acoustid_score,
        "musicbrainz_search_score": musicbrainz_search_score,
        "heuristic_score": heuristic_score,
        "confidence_score": canonical.confidence_score,
        "confidence_tier": confidence_tier,
        "confidence_state": canonical.state.value,
        "identity_proof": canonical.identity_proof.value,
        "reason": reason,
        "conflicts": list(canonical.conflicts),
        "hard_conflicts": canonical.hard_conflicts,
        "warnings": list(canonical.warnings),
        "review_reasons": list(canonical.review_reasons),
        "review_required": review_required,
        "action_allowed": attach_without_review,
        "identity_verified": attach_without_review,
        "action_eligibility": {
            "attach_without_review": attach_without_review,
            "destructive_use": False,
        },
        "eligibility_reason": canonical.eligibility_reason,
        "destructive_use_permitted": False,
        "recommended_action": recommended_action,
        "requires_confirmation": requires_confirmation,
        "safety_result": safety_result,
        "safety_key": safety_key,
    }
    return MatchingDecision(
        input=input_payload,
        identity=identity_payload,
        evidence=evidence_payload,
        ai=ai_payload,
        decision=decision_payload,
        candidate={
            "candidate_index": candidate.get("candidate_index", -1),
            "source": source,
            "match_method": _s(candidate.get("match_method") or source),
            "score": _finite_number(candidate.get("score")) or 0,
            "duration": candidate.get("duration", ""),
            "mb_albumids": list(candidate.get("mb_albumids") or ([] if not release_id else [release_id])),
        },
    )


#: Display strings per canonical safety key. Presentation only -- the key
#: itself is decided by evaluate_recording_candidate().
_RECORDING_SAFETY_PRESENTATION = {
    "none": ("No verified match", "low", "Search MusicBrainz manually"),
    "conflict": ("Conflict", "low", "Reject candidate"),
    "review": ("Needs review", "medium", "Use this candidate after review"),
    "safe": ("Safe to attach", "high", "Attach Recording ID"),
}


def compute_decision_version(item_id: Any, decision: "MatchingDecision") -> str:
    """Server-generated fingerprint of one candidate's matching decision.

    Derived only from stable, already-sanitized decision fields (never
    secrets, raw provider payloads, unstable timestamps, candidate display
    order, or transient UI-only state) so a caller can detect that the
    displayed decision is stale by the time an attach request arrives --
    it proves the decision hasn't changed, it never grants authority on
    its own.

    Schema 2 (`drv2:`) widens the fingerprinted surface to (at least) the
    full set of trusted evidence actually shown to the user and relied on
    by the confirmed-review attach path: identity fields, conflicts/
    warnings, review/confirmation flags, safety key, confidence score,
    action eligibility, eligibility reason, candidate source, and
    deterministic AcoustID fingerprint provenance. Schema 1 (`drv1:`)
    omitted enough of that evidence that a stale decision could still pass
    the version check. A `drv1:` value submitted against this schema will
    simply never equal a freshly computed `drv2:` value, so it is
    correctly rejected as stale by the caller's own version comparison --
    no separate schema-detection code is required.
    """
    identity = decision.identity
    d = decision.decision
    evidence = decision.evidence if isinstance(decision.evidence, dict) else {}
    acoustid = evidence.get("acoustid") or {}
    candidate = decision.candidate if isinstance(decision.candidate, dict) else {}
    action_eligibility = d.get("action_eligibility") or {}
    payload = {
        "schema": 2,
        "contract_version": 2,
        "item_id": _s(item_id),
        "resolved_recording_id": _s(identity.get("resolved_recording_id")),
        "evaluated_candidate_recording_id": _s(identity.get("evaluated_candidate_recording_id")),
        "release_id": _s(identity.get("release_id")),
        "release_group_id": _s(identity.get("release_group_id")),
        "conflicts": sorted(d.get("conflicts") or []),
        "warnings": sorted(d.get("warnings") or []),
        "review_required": bool(d.get("review_required")),
        "requires_confirmation": bool(d.get("requires_confirmation")),
        "safety_key": _s(d.get("safety_key")),
        "confidence_score": _finite_number(d.get("confidence_score")),
        "attach_without_review": bool(action_eligibility.get("attach_without_review")),
        "destructive_use": bool(action_eligibility.get("destructive_use")),
        "eligibility_reason": _s(d.get("eligibility_reason")),
        "candidate_source": _s(candidate.get("source")),
        "fingerprint_attempted": bool(acoustid.get("fingerprint_attempted")),
        "fingerprint_matched": bool(acoustid.get("fingerprint_matched")),
        "fingerprint_status": _s(acoustid.get("status")),
        "mapped_recording_id": _s(acoustid.get("mapped_recording_id")),
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(blob.encode("utf-8")).hexdigest()[:24]
    return f"drv2:{digest}"


def build_album_matching_decision(
    *,
    current: Mapping[str, Any],
    candidate: Mapping[str, Any],
    items: Optional[Iterable[Mapping[str, Any]]] = None,
    mb_tracks: Optional[Sequence[Mapping[str, Any]]] = None,
    ai_state: Optional[AiState] = None,
    similarity_fn: Optional[SimilarityFn] = None,
) -> MatchingDecision:
    current = current if isinstance(current, Mapping) else {}
    candidate = candidate if isinstance(candidate, Mapping) else {}
    similarity = similarity_fn or _similarity

    candidate_rg_id = _uuid(candidate.get("mb_releasegroupid") or candidate.get("release_group_id"))
    candidate_rel_id = _uuid(candidate.get("mb_albumid") or candidate.get("release_id"))
    candidate_art_id = _uuid(candidate.get("mb_albumartistid") or candidate.get("artist_id"))

    local_rg_id = _uuid(current.get("mb_releasegroupid") or current.get("release_group_id"))
    local_rel_id = _uuid(current.get("mb_albumid") or current.get("release_id"))
    local_art_id = _uuid(current.get("mb_albumartistid") or current.get("artist_id"))

    local_album = _s(current.get("album") or current.get("title"))
    local_artist = _s(current.get("albumartist") or current.get("artist"))
    candidate_album = _s(candidate.get("album") or candidate.get("release_group_title") or candidate.get("release_title") or candidate.get("title"))
    candidate_artist = _s(candidate.get("albumartist") or candidate.get("release_artist") or candidate.get("artist"))

    album_score: Optional[float] = None
    warnings: List[str] = []
    if local_album and candidate_album:
        album_score = similarity(local_album, candidate_album)
    elif not local_album and not candidate_album:
        warnings.append("album_title_missing")
    elif not local_album:
        warnings.append("local_album_title_missing")
    else:
        warnings.append("candidate_album_title_missing")

    artist_score: Optional[float] = None
    if local_artist and candidate_artist:
        artist_score = similarity(local_artist, candidate_artist)
    elif not local_artist and not candidate_artist:
        warnings.append("artist_missing")
    elif not local_artist:
        warnings.append("local_artist_missing")
    else:
        warnings.append("candidate_artist_missing")

    candidate_for_engine = dict(candidate)
    track_list = [dict(row) for row in (mb_tracks or [])]
    if track_list:
        candidate_for_engine["tracks"] = track_list
    item_list = [dict(row) for row in (items or [])]
    canonical = evaluate_release_group_candidate(
        dict(current),
        candidate_for_engine,
        local_tracks=item_list,
        trust_model="existing_library",
    )
    canonical_dict = canonical.to_dict()
    alignment = canonical.track_alignment

    conflicts: List[str] = list(canonical.conflicts)
    for warning in canonical.review_reasons:
        if warning not in warnings and warning not in conflicts:
            warnings.append(warning)
    for missing in canonical.missing_evidence:
        if missing not in warnings:
            warnings.append(missing)

    if local_art_id and candidate_art_id and local_art_id != candidate_art_id and "artist_id_conflict" not in conflicts:
        conflicts.append("artist_id_conflict")
    elif local_artist and candidate_artist and artist_score is not None and artist_score < 0.50 and "artist_conflict" not in conflicts:
        conflicts.append("artist_conflict")

    if not candidate_rg_id and "release_group_id_missing" not in warnings:
        warnings.append("release_group_id_missing")
    elif local_rg_id and candidate_rg_id and local_rg_id != candidate_rg_id and "release_group_conflict" not in conflicts:
        conflicts.append("release_group_conflict")

    matched_count = int(alignment.matched_count)
    expected_count = len(track_list)

    if item_list and track_list:
        if matched_count == 0 and "no_tracks_matched" not in conflicts:
            conflicts.append("no_tracks_matched")
        elif matched_count < (0.50 * len(item_list)) and "large_tracklist_mismatch" not in conflicts:
            conflicts.append("large_tracklist_mismatch")
        elif matched_count < len(item_list) and "tracklist_mismatch" not in warnings:
            warnings.append("tracklist_mismatch")

    scores = [s for s in [album_score, artist_score] if s is not None]
    if scores:
        confidence_score = _round_score(sum(scores) / len(scores))
        if len(scores) < 2:
            confidence_score = _round_score(confidence_score * 0.75)
    else:
        confidence_score = 0.0
    confidence_score = max(confidence_score, _round_score(float(canonical.score or 0.0)))

    # ARCH-002 Part 3: identity and action-eligibility now come from the
    # canonical evaluator's own identity_proof/coverage fields instead of a
    # second, independent local computation. identity_proof distinguishes
    # real identity (RG-ID match, or real per-track deterministic proof)
    # from insufficient evidence; can_auto_accept(VERIFIED_SUBSET) is the
    # ground truth for whether that identity is backed by enough track-
    # level evidence to act on the local tracks present -- this function
    # has never required the whole release to exist locally (see
    # tests.test_arch002_matching_corpus.TestArch002PartialAlbumIdentity),
    # so VERIFIED_SUBSET, not FULL_RELEASE, is the correct scope here.
    identity_verified = bool(candidate_rg_id and not conflicts and canonical.identity_proof != IdentityProof.INSUFFICIENT)
    canonical_auto_ok = canonical.can_auto_accept(_ALBUM_DECISION_POLICY)

    # #303: say how to get past review when the only gap is fingerprint
    # evidence. no_result (AcoustID answered, the recording is simply not in
    # its database) is a DIFFERENT fact from unavailable (no key / outage /
    # rejected key -- the lookup never ran) and must not be reported with the
    # "not configured or not reachable" wording. Unavailable outranks
    # no_result when both appear (a provider outage would have produced the
    # empty answers too).
    if "acoustid_unavailable" in warnings:
        acoustid_hint = (" No AcoustID fingerprint evidence was available (AcoustID not configured or not reachable): "
                         "set ACOUSTID_API_KEY and re-check, or confirm the match manually in Review.")
    elif "acoustid_no_result" in warnings:
        acoustid_hint = (" AcoustID returned no fingerprint match for these files "
                         "(the recording is not in the AcoustID database): confirm the match manually in Review.")
    else:
        acoustid_hint = ""

    if conflicts:
        safety_result = "Conflict"
        safety_key = "conflict"
        confidence_tier = "low"
        reason_code = conflicts[0]
        recommended_action = "Reject candidate"
        eligibility_reason = f"Candidate has identity conflicts: {', '.join(conflicts)}"
        action_allowed = False
        review_required = True
    elif not candidate_rg_id:
        safety_result = "Needs review"
        safety_key = "review"
        confidence_tier = "medium"
        reason_code = "release_group_missing"
        recommended_action = "Resolve Release Group ID before canonical import"
        eligibility_reason = "Release ID alone is edition evidence; Release Group ID must be resolved before canonical album action."
        action_allowed = False
        review_required = True
    elif not identity_verified:
        safety_result = "Needs review"
        safety_key = "review"
        confidence_tier = "medium"
        reason_code = "review_required"
        recommended_action = "Review candidate before attaching"
        eligibility_reason = "Candidate has valid Release Group ID but requires review to verify local album equivalence." + acoustid_hint
        action_allowed = False
        review_required = True
    elif not canonical_auto_ok:
        safety_result = "Needs review"
        safety_key = "review"
        confidence_tier = "medium"
        reason_code = "rgid_match_without_track_evidence"
        recommended_action = "Review candidate before attaching"
        eligibility_reason = "Release Group ID matches, but no track-level evidence confirms it for the tracks present; review before attaching." + acoustid_hint
        action_allowed = False
        review_required = True
    else:
        safety_result = "Safe to attach"
        safety_key = "safe"
        confidence_tier = "high"
        reason_code = "identity_verified"
        recommended_action = "Use candidate"
        eligibility_reason = "Album Release Group identity verified with local proof."
        action_allowed = True
        review_required = False

    identity_payload = {
        "release_group_id": candidate_rg_id or local_rg_id,
        "release_id": candidate_rel_id or local_rel_id,
        "artist_id": candidate_art_id or local_art_id,
        "mb_releasegroupid": candidate_rg_id or local_rg_id,
        "mb_albumid": candidate_rel_id or local_rel_id,
    }
    evidence_payload = {
        "album_score": album_score,
        "artist_score": artist_score,
        "matched_count": matched_count,
        "expected_count": expected_count,
        "unmatched_local_count": alignment.unmatched_local_count,
        "missing_count": alignment.missing_count,
        "canonical_engine": "backend.matching.evaluate_release_group_candidate",
        "canonical_match": canonical_dict,
    }
    ai_payload = (ai_state or AiState()).to_dict()

    # req-7: the matching decision answers several independent questions that
    # were previously collapsed into one `safety_key`. Surface them as
    # distinct serialized dimensions so a later step (and the UI) can show
    # exactly which check passed or failed, without re-deriving it. These are
    # descriptive only -- `action_allowed` remains the single authorization
    # field; nothing here grants authority.
    raw_rg = _s(candidate.get("mb_releasegroupid") or candidate.get("release_group_id"))
    id_syntax_status = "valid" if candidate_rg_id else ("malformed" if raw_rg else "absent")
    proof_value = _s(getattr(canonical.identity_proof, "value", canonical.identity_proof))
    recording_verification = {
        IdentityProof.CONFIRMED_RELEASE.value: "complete_release",
        IdentityProof.DETERMINISTIC_TRACK_RECORDING_ID.value: "recording_id_or_fingerprint",
        IdentityProof.DETERMINISTIC_METADATA_SLOT.value: "deterministic_metadata_slot",
        IdentityProof.RELEASE_GROUP_ID.value: "release_group_only",
    }.get(proof_value, "none")
    decision_dimensions = {
        "identifier_syntax": {
            "ok": bool(candidate_rg_id) or (not raw_rg),
            "status": id_syntax_status,
            "detail": "Release Group identifier is a well-formed MBID." if candidate_rg_id
            else ("Provided Release Group identifier is not a valid MBID." if raw_rg
                  else "No Release Group identifier provided."),
        },
        "mb_entity_lookup": {
            "ok": bool(candidate_rg_id and track_list),
            "status": "resolved" if (candidate_rg_id and track_list) else ("no_tracks" if candidate_rg_id else "unresolved"),
            "detail": f"MusicBrainz release resolved with {len(track_list)} track(s)." if track_list
            else "No MusicBrainz release/tracklist resolved for this candidate.",
        },
        "album_identity_verification": {
            "ok": bool(identity_verified),
            "status": "verified" if identity_verified else "unverified",
            "detail": eligibility_reason,
        },
        "downloaded_recording_verification": {
            "ok": recording_verification not in ("none", "release_group_only"),
            "status": recording_verification,
            "detail": f"Per-track identity proof: {proof_value or 'insufficient'}.",
        },
        "import_eligibility": {
            "ok": bool(action_allowed),
            "status": "allowed" if action_allowed else ("blocked" if conflicts else "review_required"),
            "detail": recommended_action,
        },
    }

    # #813: a VALIDATED Release Group with NO hard conflicts is something a
    # human may deliberately confirm-and-import from Review, even when the
    # evidence is not strong enough for AUTOMATIC action (identity_proof below
    # DETERMINISTIC, e.g. a correct album whose recordings are simply not in
    # AcoustID and carry no embedded MB tags). This is descriptive only and is
    # strictly weaker than `action_allowed`: it NEVER authorizes automatic or
    # destructive action (the auto-enqueue gate still keys off action_allowed),
    # it only tells the UI it may offer an explicit, logged, human-confirmed
    # import via the existing controlled confirmed-import path. A hard conflict
    # (wrong RG, artist/recording contradiction, off-release fingerprint) or a
    # missing Release Group withholds it -- that is real evidence against the
    # match, not a mere lack of proof.
    manual_import_allowed = bool(candidate_rg_id and not conflicts)

    decision_payload = {
        "confidence_score": confidence_score,
        "confidence_tier": confidence_tier,
        "confidence_source": "release_group" if candidate_rg_id else "metadata",
        "identity_verified": identity_verified,
        "identity_proof": proof_value,
        "review_required": review_required,
        "action_allowed": action_allowed,
        "manual_import_allowed": manual_import_allowed,
        "reason_code": reason_code,
        "reason": eligibility_reason,
        "eligibility_reason": eligibility_reason,
        "safety_result": safety_result,
        "safety_key": safety_key,
        "recommended_action": recommended_action,
        "conflicts": sorted(set(conflicts)),
        "warnings": sorted(set(warnings)),
        "explanation": eligibility_reason,
        "dimensions": decision_dimensions,
    }

    return MatchingDecision(
        input={"current": current, "current_album": current, "candidate": candidate},
        identity=identity_payload,
        evidence=evidence_payload,
        ai=ai_payload,
        decision=decision_payload,
        candidate=dict(candidate),
    )
