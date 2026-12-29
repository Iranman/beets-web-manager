"""Canonical single-recording evaluator (ARCH-002).

Evaluates ONE local audio track against ONE candidate MusicBrainz recording
and returns the final identity/safety decision. Album-level evaluation lives
in ``evidence.evaluate_release_group_candidate``; this module is its
recording-level counterpart and shares the same vocabulary
(``AcoustIDStatus``, ``ConfidenceState``) and the same AcoustID hit
semantics as ``track_alignment`` (score >= 80, ambiguity window of 3 points).

Permanent identity rules enforced here:

* MusicBrainz Recording ID is canonical track identity.
* An existing embedded Recording ID that equals the candidate is
  deterministic evidence; one that differs is a hard conflict.
* An AcoustID fingerprint confirming the candidate is deterministic
  evidence; one confirming a *different* recording is a hard conflict.
* AcoustID no-result / unavailable are never conflicts.
* An ambiguous AcoustID result requires review unless an embedded
  Recording ID match independently resolves identity.
* Text similarity (title/artist/album/filename/duration/position) is
  supporting evidence only. It never overrides a deterministic conflict and
  never authorizes an unattended attach by itself.
* AI opinion is never identity evidence; disagreement is a warning.

Callers (``backend.matching_contract.build_recording_matching_decision``)
sanitize and collect provider fields; every final decision field
(attach eligibility, safety key, confidence state, conflicts, review
reasons) comes from ``evaluate_recording_candidate``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

from .models import AcoustIDStatus, ConfidenceState
from .normalize import _ALBUM_TRACK_VERSION_MARKER_RE, normalize_artist, normalize_title
from .normalize import similarity as _default_similarity
from .track_alignment import _acoustid_status_for_target, _hit_recording_id, _hit_score, strong_only_agrees

SimilarityFn = Callable[[str, str], float]

#: AcoustID hit score floor (0..100 scale) shared with track_alignment.
ACOUSTID_MIN_SCORE = 80.0

# Text-evidence thresholds. These classify supporting evidence and
# conflicts; none of them authorizes action on its own.
TITLE_STRONG = 0.82
TITLE_CONFLICT_BELOW = 0.68
ARTIST_STRONG = 0.72
ARTIST_CONFLICT_BELOW = 0.68
ALBUM_CONFLICT_BELOW = 0.55
DURATION_MATCH_SECONDS = 4.0
DURATION_TOLERANCE_SECONDS = 10.0


class RecordingIdentityProof(str, Enum):
    """How the candidate Recording ID's identity with the local audio was
    established. Only the three deterministic values can authorize an
    unattended attach; TEXTUAL_SUPPORT is real evidence for ranking and
    review, never proof."""

    INSUFFICIENT = "insufficient"
    TEXTUAL_SUPPORT = "textual_support"
    EMBEDDED_RECORDING_ID = "embedded_recording_id"
    ACOUSTID_RECORDING_ID = "acoustid_recording_id"
    MULTI_SOURCE_DETERMINISTIC = "multi_source_deterministic"

    @property
    def deterministic(self) -> bool:
        return self in _DETERMINISTIC_PROOFS


_DETERMINISTIC_PROOFS = frozenset({
    RecordingIdentityProof.EMBEDDED_RECORDING_ID,
    RecordingIdentityProof.ACOUSTID_RECORDING_ID,
    RecordingIdentityProof.MULTI_SOURCE_DETERMINISTIC,
})


#: Conflicts that make a candidate unusable until resolved ("Conflict").
#: Every other conflict code is review-only ("Needs review").
HARD_CONFLICTS = frozenset({
    "fingerprint_conflict",
    "fingerprint_provenance_conflict",
    "fingerprint_recording_id_conflict",
    "recording_id_source_conflict",
    "recording_id_conflict",
    "title_conflict",
    "artist_conflict",
    "release_group_conflict",
})


@dataclass(frozen=True)
class AcoustIDRecordingEvidence:
    """Fingerprint evidence for one local file relative to one candidate.

    ``status`` is the canonical five-state value. ``recording_id`` is the
    recording AcoustID actually pointed at (the candidate when CONFIRMED,
    the competing recording when CONFLICT). ``provenance`` preserves the
    legacy per-candidate classification label for display/versioning.
    """

    status: AcoustIDStatus = AcoustIDStatus.UNAVAILABLE
    recording_id: str = ""
    score: float = 0.0
    provenance: str = "not_attempted"
    provenance_conflict: bool = False
    source: str = "none"

    @property
    def confirmed(self) -> bool:
        return self.status == AcoustIDStatus.CONFIRMED and not self.provenance_conflict

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status.value,
            "recording_id": self.recording_id,
            "score": round(float(self.score), 3),
            "provenance": self.provenance,
            "provenance_conflict": self.provenance_conflict,
            "source": self.source,
        }


def _norm_id(value: Any) -> str:
    return str(value or "").strip().lower()


def acoustid_evidence_from_hits(
    hits: Optional[Sequence[Mapping[str, Any]]],
    candidate_recording_id: str,
    *,
    release_recording_ids: Optional[Iterable[str]] = None,
    candidate_title: str = "",
) -> AcoustIDRecordingEvidence:
    """Classify a real AcoustID lookup result set against one candidate.

    ``hits is None`` means no lookup happened (UNAVAILABLE); an empty list
    means the lookup returned nothing (NO_RESULT). Uses exactly the same
    per-target classification as album track alignment; pass the target
    release's recording IDs and the candidate's title to get alignment's
    release-aware tie handling (track_alignment._acoustid_status_for_hits).
    """
    if hits is None:
        return AcoustIDRecordingEvidence(status=AcoustIDStatus.UNAVAILABLE, provenance="not_attempted", source="hits")
    rows = [dict(hit) for hit in hits if isinstance(hit, Mapping)]
    target = _norm_id(candidate_recording_id)
    status, _positives, _conflicts = _acoustid_status_for_target(
        {"acoustid_hits": rows}, target, release_recording_ids=release_recording_ids, target_title=candidate_title)
    scored = sorted(
        ((_hit_recording_id(hit), _hit_score(hit)) for hit in rows if _hit_recording_id(hit)),
        key=lambda row: (-row[1], row[0]),
    )
    recording_id = ""
    score = 0.0
    if status == AcoustIDStatus.CONFIRMED:
        recording_id = target
        score = max((s for rid, s in scored if rid == target), default=0.0)
    elif status in (AcoustIDStatus.CONFLICT, AcoustIDStatus.AMBIGUOUS) and scored:
        recording_id, score = scored[0]
    provenance = {
        AcoustIDStatus.CONFIRMED: "verified",
        AcoustIDStatus.CONFLICT: "mismatch",
        AcoustIDStatus.AMBIGUOUS: "ambiguous",
        AcoustIDStatus.NO_RESULT: "attempted_no_match",
        AcoustIDStatus.UNAVAILABLE: "not_attempted",
    }[status]
    return AcoustIDRecordingEvidence(
        status=status,
        recording_id=recording_id,
        score=round(score / 100.0, 3),
        provenance=provenance,
        source="hits",
    )


_FINGERPRINT_MISMATCH_STATUSES = {"mismatch", "conflict", "rejected"}
_FINGERPRINT_VALID_STATUSES = {"matched", "verified", "confirmed"}


def acoustid_evidence_from_claims(
    *,
    attempted: bool,
    matched: bool,
    status: str,
    mapped_recording_id: str,
    score: float,
    candidate_recording_id: str,
    threshold: float = ACOUSTID_MIN_SCORE / 100.0,
) -> AcoustIDRecordingEvidence:
    """Classify per-candidate fingerprint *claims* (attempted/matched/status/
    mapped_recording_id) as one coherent state. Used when the caller has no
    raw hit set. Contradictory combinations fail closed as a provenance
    conflict -- never as verified evidence."""
    status = (status or "").strip().lower()
    mapped = _norm_id(mapped_recording_id)
    target = _norm_id(candidate_recording_id)
    if status in _FINGERPRINT_MISMATCH_STATUSES:
        return AcoustIDRecordingEvidence(AcoustIDStatus.CONFLICT, mapped, score, "mismatch", False, "claims")
    if status == "ambiguous":
        return AcoustIDRecordingEvidence(AcoustIDStatus.AMBIGUOUS, mapped, score, "ambiguous", False, "claims")
    if attempted and matched and status in _FINGERPRINT_VALID_STATUSES:
        if mapped and score >= threshold:
            if target and mapped != target:
                return AcoustIDRecordingEvidence(AcoustIDStatus.CONFLICT, mapped, score, "verified", False, "claims")
            return AcoustIDRecordingEvidence(AcoustIDStatus.CONFIRMED, mapped, score, "verified", False, "claims")
        return AcoustIDRecordingEvidence(AcoustIDStatus.AMBIGUOUS, mapped, 0.0, "incomplete", False, "claims")
    if (not attempted and matched) or (status in _FINGERPRINT_VALID_STATUSES and not (attempted and matched)):
        return AcoustIDRecordingEvidence(AcoustIDStatus.UNAVAILABLE, "", 0.0, "invalid_provenance", True, "claims")
    if attempted and not matched:
        return AcoustIDRecordingEvidence(AcoustIDStatus.NO_RESULT, "", 0.0, "attempted_no_match", False, "claims")
    return AcoustIDRecordingEvidence(AcoustIDStatus.UNAVAILABLE, "", 0.0, "not_attempted", False, "claims")


_VERSION_MARKERS = {
    "live": "live",
    "unplugged": "live",
    "remix": "remix",
    "mix": "remix",
    "rmx": "remix",
    "demo": "demo",
    "acoustic": "acoustic",
    "instrumental": "instrumental",
    "karaoke": "instrumental",
    "cappella": "acappella",
    "acappella": "acappella",
    "acapella": "acappella",
    "capella": "acappella",
    "clean": "clean",
    "edit": "edit",
    "extended": "edit",
}
_WORD_RE = re.compile(r"[a-z]+")
# A featured-artist credit ("feat. Clean Bandit", "(with Live Crew)") names
# people, not a version: it runs to the end of its bracket or to " - ".
# The "with" branch consumes its opening bracket rather than using a
# lookbehind, so no "\s*" can start at an arbitrary position (CodeQL
# py/polynomial-redos). A bracket is not a word: the markers are unchanged.
_FEAT_CREDIT_RE = re.compile(
    r"(?:\b(?:feat|ft|featuring)\b\.?|[(\[]\s*with\b)(?:(?!\s[-\u2013\u2014]\s)[^()\[\]])*")


def version_markers(title: str) -> frozenset:
    """Recording-version qualifiers in a raw title (live/remix/demo/...).
    Title normalization intentionally strips these, so they are compared
    here as separate evidence. Remaster/mono/stereo are ignored: MusicBrainz
    normally keeps those on the same recording."""
    words = _WORD_RE.findall(_FEAT_CREDIT_RE.sub(" ", (title or "").casefold()))
    found = {_VERSION_MARKERS[w] for i, w in enumerate(words)
             # "Original Mix" names the default version (store/Beatport naming), not a remix.
             if w in _VERSION_MARKERS and not (w == "mix" and i and words[i - 1] == "original")}
    # "Single Version" is its own recording (owner policy: counted when missing);
    # a bare "single" ("Single Ladies") is not a qualifier.
    if any(w == "single" and words[i + 1] == "version" for i, w in enumerate(words[:-1])):
        found.add("single")
    return frozenset(found)


#: Equivalent-recording rule (owner decision 2026-12-26: "be flexible" when no
#: certain method exists). AcoustID's top recording differs from the wanted
#: one, but the evidence says it is the same song and the same version: equal
#: normalized artist and title, MusicBrainz lengths within
#: DURATION_MATCH_SECONDS, a strong score, and no version qualifier on either
#: recording or its release groups. Bump the version when a condition changes.
EQUIVALENT_RECORDING_RULE = "equivalent_recording/v1"
#: Well above the 80 identity floor: a 90+ AcoustID score is a near-certain
#: fingerprint match, so the only open question is which MB duplicate it names.
EQUIVALENT_RECORDING_MIN_SCORE = 90.0
#: Release-group secondary types that mark a different version of a song.
_EQUIVALENT_BLOCKED_RG_TYPES = frozenset({"live", "remix", "dj-mix", "demo"})
_EXTRA_VERSION_RE = re.compile(
    r"\b(?:acc?app?ell?a|a\s+capp?ell?a|censored|dirty|unplugged|rmx|karaoke|session|take|"
    r"re-?record(?:ed|ing)?)\b",
    re.IGNORECASE)
#: Version words in a release-group title's qualifier ("Album (clean)").
#: Narrower than for recordings: "Deluxe", "Bonus" or "Remastered" on an album
#: say nothing about which recording a track is.
_RG_VERSION_RE = re.compile(
    r"\b(?:clean|explicit|censored|edited|live|unplugged|instrumentals?|acc?app?ell?as?|"
    r"a\s+capp?ell?as?|karaoke|remix(?:es)?|re-?record(?:ed|ing)?)\b",
    re.IGNORECASE)
_QUALIFIER_CLOSER_RE = re.compile(r"[)\]}]")


def _qualifier_texts(title: str) -> List[str]:
    """Bracketed and trailing " - " qualifier texts of a title, in order.

    The same matches the former regex ``[(\\[{]([^)\\]}]*)[)\\]}]|\\s-\\s(.*)$``
    gave under finditer, in linear time: that regex was quadratic on unclosed
    brackets and on repeated " - " (CodeQL py/polynomial-redos). An opener
    pairs with the next closer of any kind, so "Song (Live (2001))" still
    yields "Live (2001" and keeps its "live" marker."""
    s = title or ""
    n = len(s)
    texts: List[str] = []
    close = newline = -1  # cached next closer / next newline; both only move forward
    i = 0
    while i < n:
        if s[i] in "([{":
            if close <= i:
                m = _QUALIFIER_CLOSER_RE.search(s, i + 1)
                close = m.start() if m else n
            if close < n:
                texts.append(s[i + 1:close])
                i = close + 1
                continue
        elif s[i].isspace() and s[i + 1:i + 2] == "-" and s[i + 2:i + 3].isspace():
            # "(.*)$": the rest of the line, only when that line ends the
            # string (a single trailing newline may follow).
            if newline < i + 3:
                newline = s.find("\n", i + 3)
                newline = n if newline < 0 else newline
            if newline >= n - 1:
                texts.append(s[i + 3:newline])
                break
        i += 1
    return texts


def recording_version_markers(title: str = "", disambiguation: str = "",
                              secondary_types: Iterable[str] = ()) -> List[str]:
    """Version qualifiers of one MusicBrainz recording, strict form, for the
    equivalent-recording rule: words in the title's bracketed or " - "
    qualifier (MB style puts versions there, so a core title such as "Live
    Forever" is not a marker), the whole disambiguation, and blocked
    release-group secondary types."""
    texts = _qualifier_texts(title)
    texts.append(disambiguation or "")
    found = set()
    for text in texts:
        found |= set(version_markers(text))
        found |= {m.group(0).casefold() for m in _ALBUM_TRACK_VERSION_MARKER_RE.finditer(text)}
        found |= {m.group(0).casefold() for m in _EXTRA_VERSION_RE.finditer(text)}
    found |= {f"release_group:{t}" for t in (str(x).casefold() for x in secondary_types or ())
              if t in _EQUIVALENT_BLOCKED_RG_TYPES}
    return sorted(found)


def release_group_title_markers(titles: Iterable[str]) -> List[str]:
    """Version words in release-group title qualifiers ("Album (clean)")."""
    found = set()
    for title in titles or ():
        for text in _qualifier_texts(str(title or "")):
            found |= {f"release_group:{w.group(0).casefold()}" for w in _RG_VERSION_RE.finditer(text)}
    return sorted(found)


def _seconds(value: Any) -> Optional[float]:
    number = _num(value)
    return number if number is not None and number > 0 else None


_FILENAME_PREFIX_RE = re.compile(r"^\s*\d{1,3}\s*[-_.)\s]\s*")


def filename_title(filename: str) -> str:
    stem = (filename or "").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    if "." in stem:
        stem = stem.rsplit(".", 1)[0]
    stem = _FILENAME_PREFIX_RE.sub("", stem).strip()
    if " - " in stem:
        stem = stem.split(" - ")[-1].strip()
    return stem


@dataclass
class RecordingMatchResult:
    candidate_recording_id: str
    existing_recording_id: str
    acoustid: AcoustIDRecordingEvidence
    identity_proof: RecordingIdentityProof
    state: ConfidenceState
    safety_key: str
    title_score: float = 0.0
    artist_score: float = 0.0
    album_score: float = 0.0
    filename_score: float = 0.0
    duration_status: str = "unknown"
    duration_delta: Optional[float] = None
    position_status: str = "unknown"
    year_status: str = "unknown"
    release_group_status: str = "unknown"
    confidence_score: float = 0.0
    title_mismatch_overridden: bool = False
    positives: List[str] = field(default_factory=list)
    conflicts: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    review_reasons: List[str] = field(default_factory=list)
    eligibility_reason: str = ""

    @property
    def hard_conflicts(self) -> List[str]:
        return [c for c in self.conflicts if c in HARD_CONFLICTS]

    @property
    def attach_eligible(self) -> bool:
        return self.safety_key == "safe"

    def can_auto_attach(self) -> bool:
        """The single authority for attaching this Recording ID to the local
        file without human confirmation. Never true without deterministic
        identity proof and never true with any conflict."""
        return bool(
            self.safety_key == "safe"
            and self.identity_proof.deterministic
            and not self.conflicts
        )

    def identity_established(self) -> bool:
        """The local audio IS this recording: deterministic proof and no
        hard conflict. Independent of attach readiness (release-group
        context, review-only field disagreements), for workflows that need
        only recording identity."""
        return bool(self.candidate_recording_id and self.identity_proof.deterministic and not self.hard_conflicts)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "candidate_recording_id": self.candidate_recording_id,
            "existing_recording_id": self.existing_recording_id,
            "acoustid": self.acoustid.to_dict(),
            "identity_proof": self.identity_proof.value,
            "confidence_state": self.state.value,
            "safety_key": self.safety_key,
            "confidence_score": round(float(self.confidence_score), 3),
            "positives": list(self.positives),
            "conflicts": list(self.conflicts),
            "hard_conflicts": self.hard_conflicts,
            "warnings": list(self.warnings),
            "review_reasons": list(self.review_reasons),
            "action_eligibility": {
                "attach_without_review": self.can_auto_attach(),
                "destructive_use": False,
            },
            "eligibility_reason": self.eligibility_reason,
        }


def _num(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except Exception:
        return None
    return number if number == number and number not in (float("inf"), float("-inf")) else None


def _add(target: List[str], code: str) -> None:
    if code and code not in target:
        target.append(code)


def evaluate_recording_candidate(
    local: Mapping[str, Any],
    candidate: Mapping[str, Any],
    *,
    acoustid: Optional[AcoustIDRecordingEvidence] = None,
    recording_id_source_conflict: bool = False,
    release_group_source_conflict: bool = False,
    selected_release_not_linked: bool = False,
    ai_recording_id: str = "",
    heuristic_score: float = 0.0,
    similarity_fn: Optional[SimilarityFn] = None,
) -> RecordingMatchResult:
    """Evaluate one local track against one candidate recording.

    ``local`` keys: title, artist, albumartist, album, year, track,
    duration_seconds, filename, recording_id (existing embedded
    mb_trackid), release_group_id (existing embedded).

    ``candidate`` keys: recording_id (resolved from deterministic MB
    sources; "" when sources disagree -- pass recording_id_source_conflict),
    title, artist, release_title, release_year, duration_seconds,
    track_position, release_group_id, release_id.

    ``heuristic_score`` is a 0..1 display/ranking figure only; it never
    changes the decision.
    """
    sim = similarity_fn or _default_similarity
    local = local if isinstance(local, Mapping) else {}
    candidate = candidate if isinstance(candidate, Mapping) else {}
    acoustid = acoustid or AcoustIDRecordingEvidence()

    rec_id = _norm_id(candidate.get("recording_id"))
    existing_id = _norm_id(local.get("recording_id"))
    local_title = str(local.get("title") or "")
    local_artist = str(local.get("artist") or local.get("albumartist") or "")
    local_album_artist = str(local.get("albumartist") or "")
    local_album = str(local.get("album") or "")
    local_year = str(local.get("year") or "")
    local_filename = str(local.get("filename") or "")
    rec_title = str(candidate.get("title") or "")
    rec_artist = str(candidate.get("artist") or "")
    release_title = str(candidate.get("release_title") or "")
    release_year = str(candidate.get("release_year") or "")

    positives: List[str] = []
    conflicts: List[str] = []
    warnings: List[str] = []
    review: List[str] = []

    # ---- text evidence (supporting only) ----
    title_score = sim(local_title, rec_title) if local_title and rec_title else 0.0
    artist_score = max(
        sim(local_artist, rec_artist) if local_artist and rec_artist else 0.0,
        sim(local_album_artist, rec_artist) if local_album_artist and rec_artist else 0.0,
    )
    album_score = sim(local_album, release_title) if local_album and release_title else 0.0
    fn_title = filename_title(local_filename)
    filename_score = sim(fn_title, rec_title) if fn_title and rec_title else 0.0

    local_duration = _num(local.get("duration_seconds"))
    rec_duration = _num(candidate.get("duration_seconds"))
    duration_delta: Optional[float] = None
    duration_status = "unknown"
    if local_duration and rec_duration and local_duration > 0 and rec_duration > 0:
        duration_delta = abs(local_duration - rec_duration)
        if duration_delta <= DURATION_MATCH_SECONDS:
            duration_status = "yes"
        elif duration_delta <= DURATION_TOLERANCE_SECONDS:
            duration_status = "tolerance"
        else:
            duration_status = "conflict"

    year_status = "unknown"
    if local_year and release_year:
        year_status = "yes" if local_year == release_year else "conflict"

    local_rgid = _norm_id(local.get("release_group_id"))
    cand_rgid = _norm_id(candidate.get("release_group_id"))
    release_group_status = "unknown"
    if local_rgid and cand_rgid:
        release_group_status = "yes" if local_rgid == cand_rgid else "conflict"

    local_track = local.get("track")
    cand_track = candidate.get("track_position")
    position_status = "unknown"
    if isinstance(local_track, int) and isinstance(cand_track, int):
        position_status = "yes" if local_track == cand_track else "conflict"

    # ---- deterministic identity evidence ----
    embedded_match = bool(existing_id and rec_id and existing_id == rec_id)
    existing_conflict = bool(existing_id and rec_id and existing_id != rec_id)
    acoustid_confirms = bool(acoustid.confirmed and rec_id and acoustid.recording_id in ("", rec_id))
    acoustid_contradicts = bool(
        acoustid.status == AcoustIDStatus.CONFLICT
        or (acoustid.confirmed and rec_id and acoustid.recording_id and acoustid.recording_id != rec_id)
    )
    if embedded_match:
        positives.append("embedded_recording_id_matches")
    if acoustid_confirms and not acoustid_contradicts:
        positives.append("acoustid_recording_confirmed")

    if embedded_match and acoustid_confirms and not acoustid_contradicts:
        proof = RecordingIdentityProof.MULTI_SOURCE_DETERMINISTIC
    elif embedded_match:
        proof = RecordingIdentityProof.EMBEDDED_RECORDING_ID
    elif acoustid_confirms and not acoustid_contradicts:
        proof = RecordingIdentityProof.ACOUSTID_RECORDING_ID
    elif rec_id and (title_score >= TITLE_STRONG or filename_score >= TITLE_STRONG):
        proof = RecordingIdentityProof.TEXTUAL_SUPPORT
    else:
        proof = RecordingIdentityProof.INSUFFICIENT

    # A deterministic identity may explain away a title difference only when
    # the artist and duration/position independently agree. "unknown" is
    # never agreement.
    corroborated = duration_status in {"yes", "tolerance"} or position_status == "yes"
    title_mismatch_overridden = bool(
        local_title and rec_title and title_score < TITLE_STRONG
        and proof.deterministic
        and artist_score >= ARTIST_STRONG
        and not existing_conflict
        and not acoustid_contradicts
        and corroborated
    )

    # ---- conflicts ----
    if acoustid.provenance_conflict:
        _add(conflicts, "fingerprint_provenance_conflict")
    if acoustid.status == AcoustIDStatus.CONFLICT:
        _add(conflicts, "fingerprint_conflict")
    if acoustid_contradicts and acoustid.recording_id and rec_id and acoustid.recording_id != rec_id:
        _add(conflicts, "fingerprint_recording_id_conflict")
    if recording_id_source_conflict:
        _add(conflicts, "recording_id_source_conflict")
    if existing_conflict:
        _add(conflicts, "recording_id_conflict")
    if local_title and rec_title and title_score < TITLE_CONFLICT_BELOW and not title_mismatch_overridden:
        _add(conflicts, "title_conflict")
    if local_artist and rec_artist and artist_score < ARTIST_CONFLICT_BELOW:
        _add(conflicts, "artist_conflict")
    if local_album and release_title and album_score < ALBUM_CONFLICT_BELOW:
        _add(conflicts, "album_conflict")
    if year_status == "conflict":
        _add(conflicts, "year_conflict")
    if duration_status == "conflict":
        _add(conflicts, "duration_conflict")
    if release_group_status == "conflict":
        _add(conflicts, "release_group_conflict")
    if position_status == "conflict" and not proof.deterministic:
        _add(conflicts, "track_position_conflict")
    if release_group_source_conflict:
        _add(conflicts, "release_group_id_source_conflict")
    if selected_release_not_linked:
        _add(conflicts, "selected_release_not_linked")

    # ---- warnings / review reasons ----
    if not cand_rgid:
        _add(warnings, "release_group_id_missing")
    ai_id = _norm_id(ai_recording_id)
    if ai_id and rec_id and ai_id != rec_id:
        _add(warnings, "ai_recording_conflict")
    if acoustid.provenance == "incomplete" and not acoustid.recording_id:
        _add(warnings, "acoustid_mapped_recording_id_missing")
    if title_mismatch_overridden:
        _add(warnings, "title_mismatch_with_strong_recording_evidence")
    local_versions = version_markers(local_title) | version_markers(fn_title if not local_title else "")
    rec_versions = version_markers(rec_title)
    if local_versions != rec_versions and (local_title or fn_title) and rec_title:
        _add(warnings, "version_qualifier_mismatch")
        if not proof.deterministic:
            _add(review, "version_qualifier_mismatch")
    if acoustid.status == AcoustIDStatus.AMBIGUOUS and not embedded_match:
        _add(warnings, "acoustid_ambiguous")
        _add(review, "acoustid_ambiguous")
    if not local_title and fn_title and rec_id:
        _add(warnings, "filename_only_title_evidence")

    hard = [c for c in conflicts if c in HARD_CONFLICTS]
    # With no title tag, the filename is the only title evidence available.
    effective_title_score = title_score if local_title else filename_score
    text_agrees = (
        (effective_title_score >= TITLE_STRONG and artist_score >= ARTIST_STRONG)
        or title_mismatch_overridden
    )

    if not rec_id:
        safety_key = "none"
        state = ConfidenceState.CONFLICT if hard else ConfidenceState.INSUFFICIENT_EVIDENCE
        eligibility_reason = (
            "Deterministic Recording ID sources disagree; resolve before attaching."
            if recording_id_source_conflict
            else "No MusicBrainz Recording ID is available."
        )
        _add(review, "recording_id_missing")
    elif hard:
        safety_key = "conflict"
        state = ConfidenceState.CONFLICT
        eligibility_reason = "Resolve conflicting deterministic evidence before attaching Recording ID."
    elif conflicts:
        safety_key = "review"
        state = ConfidenceState.REVIEW_RECOMMENDED
        eligibility_reason = "Candidate has review-only conflicts: " + ", ".join(conflicts)
        for code in conflicts:
            _add(review, code)
    elif not cand_rgid:
        safety_key = "review"
        state = ConfidenceState.REVIEW_RECOMMENDED
        eligibility_reason = "Only recording identity is supported; release-group identity is missing."
        _add(review, "release_group_id_missing")
    elif review:
        safety_key = "review"
        state = ConfidenceState.REVIEW_RECOMMENDED
        eligibility_reason = "Candidate needs review: " + ", ".join(review)
    elif not proof.deterministic:
        safety_key = "review"
        state = ConfidenceState.STRONG_MATCH if text_agrees else ConfidenceState.REVIEW_RECOMMENDED
        eligibility_reason = (
            "Text evidence supports this recording, but no embedded Recording ID or AcoustID "
            "fingerprint proves it; confirm before attaching."
        )
        _add(review, "no_deterministic_recording_proof")
    elif not text_agrees:
        safety_key = "review"
        state = ConfidenceState.REVIEW_RECOMMENDED
        eligibility_reason = "Deterministic identity lacks corroborating title/artist evidence; confirm before attaching."
        _add(review, "deterministic_identity_uncorroborated")
    else:
        safety_key = "safe"
        state = ConfidenceState.CONFIRMED
        eligibility_reason = "Recording ID can be attached from deterministic evidence without additional review."

    confidence_score = max(
        0.0,
        min(1.0, max(_num(heuristic_score) or 0.0, acoustid.score if acoustid.confirmed else 0.0)),
    )
    return RecordingMatchResult(
        candidate_recording_id=rec_id,
        existing_recording_id=existing_id,
        acoustid=acoustid,
        identity_proof=proof,
        state=state,
        safety_key=safety_key,
        title_score=title_score,
        artist_score=artist_score,
        album_score=album_score,
        filename_score=filename_score,
        duration_status=duration_status,
        duration_delta=duration_delta,
        position_status=position_status,
        year_status=year_status,
        release_group_status=release_group_status,
        confidence_score=round(confidence_score, 3),
        title_mismatch_overridden=title_mismatch_overridden,
        positives=positives,
        conflicts=conflicts,
        warnings=warnings,
        review_reasons=review,
        eligibility_reason=eligibility_reason,
    )


def verify_audio_against_request(
    hits: Optional[Sequence[Mapping[str, Any]]],
    *,
    expected_title: str = "",
    expected_artist: str = "",
    expected_recording_id: str = "",
    similarity_fn: Optional[SimilarityFn] = None,
    expected_duration_ms: Any = None,
    expected_disambiguation: str = "",
    embedded_recording_id: str = "",
    file_duration_s: Any = None,
    disambiguation_fn: Optional[Callable[[str], Optional[str]]] = None,
) -> Dict[str, Any]:
    """See ``_verify_audio_against_hits``. A weakly sourced AcoustID
    recording can neither accept nor reject on its own: a decision that
    holds only because of it becomes review (``strong_only_agrees``).

    ``disambiguation_fn(recording_id)`` returns a recording's MusicBrainz
    disambiguation ("" for none, None when unknown); the equivalent-recording
    rule cannot accept without it."""
    if disambiguation_fn is not None:
        # strong_only_agrees evaluates twice: ask MusicBrainz once per id.
        lookup, memo = disambiguation_fn, {}

        def disambiguation_fn(rid):  # noqa: F811
            if rid not in memo:
                memo[rid] = lookup(rid)
            return memo[rid]

    def run(rows):
        return _verify_audio_against_hits(rows, expected_title=expected_title, expected_artist=expected_artist,
                                          expected_recording_id=expected_recording_id, similarity_fn=similarity_fn,
                                          expected_duration_ms=expected_duration_ms,
                                          expected_disambiguation=expected_disambiguation,
                                          embedded_recording_id=embedded_recording_id,
                                          file_duration_s=file_duration_s,
                                          disambiguation_fn=disambiguation_fn)
    if hits is None:
        return run(None)
    rows = [h for h in hits if isinstance(h, Mapping)]
    full = run(rows)
    default = {**full, "decision": "review", "status": AcoustIDStatus.AMBIGUOUS.value, "conflicts": [],
               "reason": "Only a weakly sourced AcoustID link supports this result; review."}
    default.pop("reason_code", None)
    if isinstance(full.get("equivalence"), dict):
        eq = full["equivalence"]
        default["equivalence"] = {**eq, "accepted": False,
                                  "failed": list(dict.fromkeys([*eq.get("failed", []), "weak_sources_only"]))}
    return strong_only_agrees(run, rows, default, key=lambda verdict: verdict["decision"],
                              blocks=lambda verdict: verdict["decision"] == "reject" or bool(verdict["conflicts"]))


def _verify_audio_against_hits(
    hits: Optional[Sequence[Mapping[str, Any]]],
    *,
    expected_title: str = "",
    expected_artist: str = "",
    expected_recording_id: str = "",
    similarity_fn: Optional[SimilarityFn] = None,
    expected_duration_ms: Any = None,
    expected_disambiguation: str = "",
    embedded_recording_id: str = "",
    file_duration_s: Any = None,
    disambiguation_fn: Optional[Callable[[str], Optional[str]]] = None,
) -> Dict[str, Any]:
    """Canonical check that fingerprinted audio is the track that was
    requested (a downloaded file about to be imported).

    Only AcoustID hits at or above the canonical floor count, and only the
    top tier (within the shared 3-point ambiguity window) decides:

    * expected Recording ID in the top tier, every other top-tier recording
      being the same song (title/artist/version) -> accept. Ties between
      duplicate MusicBrainz recordings of one song do not change which song
      the audio is.
    * expected Recording ID at the top score (alone or tied with other
      recordings, whatever their text) -> accept: the fingerprint names the
      exact requested recording and nothing outranks it.
    * expected Recording ID in the window but below a different song's
      higher score -> review (not accepted).
    * expected Recording ID only below the top tier -> review (ambiguous).
    * expected Recording ID absent, top tier is the same song by text ->
      accept (``reason_code`` ``equivalent_recording``) when every top-tier
      recording passes the equivalent-recording rule (``_equivalence``),
      else review (a different MusicBrainz recording of that song; never
      deleted). The verdict's ``equivalence`` block records the evidence.
    * top tier is a different song -> reject (hard conflict).
    * no expected ID: the whole top tier agrees with the requested
      title/artist -> accept; only part of it -> review; none -> reject.
    * no hits / only low-score hits -> review, never a conflict.

    Returns decision (accept|review|reject), status (canonical
    AcoustIDStatus value), recording_id, score (0..1), conflicts, reason.
    """
    sim = similarity_fn or _default_similarity
    expected = _norm_id(expected_recording_id)
    if hits is None:
        return {"decision": "review", "status": AcoustIDStatus.UNAVAILABLE.value, "recording_id": "",
                "score": 0.0, "conflicts": [], "reason": "AcoustID lookup unavailable."}
    rows = [dict(h) for h in hits if isinstance(h, Mapping) and _hit_recording_id(dict(h))]
    if not rows:
        return {"decision": "review", "status": AcoustIDStatus.NO_RESULT.value, "recording_id": "",
                "score": 0.0, "conflicts": [], "reason": "No AcoustID candidate was returned for this audio."}
    high = sorted(
        (r for r in rows if _hit_score(r) >= ACOUSTID_MIN_SCORE),
        key=lambda r: (-_hit_score(r), _hit_recording_id(r)),
    )
    if not high:
        return {"decision": "review", "status": AcoustIDStatus.AMBIGUOUS.value, "recording_id": "",
                "score": round(max(_hit_score(r) for r in rows) / 100.0, 3), "conflicts": [],
                "reason": "AcoustID candidates are below the identity confidence floor."}
    top_score = _hit_score(high[0])
    tier = [r for r in high if _hit_score(r) >= top_score - 3.0]
    tier_ids = {_hit_recording_id(r) for r in tier}

    def _agrees(row: Mapping[str, Any]) -> bool:
        title = str(row.get("title") or "")
        artist = str(row.get("artist") or "")
        if not expected_title or not title:
            return False
        if sim(expected_title, title) < 0.78 or version_markers(expected_title) != version_markers(title):
            return False
        return not expected_artist or not artist or sim(expected_artist, artist) >= ARTIST_STRONG

    def _out(decision: str, status: AcoustIDStatus, row: Mapping[str, Any], reason: str, conflicts=()) -> Dict[str, Any]:
        return {
            "decision": decision,
            "status": status.value,
            "recording_id": _hit_recording_id(dict(row)),
            "score": round(_hit_score(dict(row)) / 100.0, 3),
            "conflicts": list(conflicts),
            "reason": reason,
        }

    if expected:
        if expected in tier_ids:
            chosen = next(r for r in tier if _hit_recording_id(r) == expected)
            others = [r for r in tier if _hit_recording_id(r) != expected]
            if all(_agrees(r) for r in others) and (not others or _agrees(chosen)):
                return _out("accept", AcoustIDStatus.CONFIRMED, chosen,
                            "AcoustID fingerprint confirms the requested MusicBrainz recording ID.")
            if _hit_score(chosen) >= top_score:
                # The fingerprint is linked to the exact requested Recording
                # ID at the best score. Other recordings AcoustID links to
                # the same fingerprint (shared score, often mislinked
                # submissions) do not outrank it, so they do not unprove it.
                return _out("accept", AcoustIDStatus.CONFIRMED, chosen,
                            "AcoustID's top match is the requested MusicBrainz recording ID "
                            f"(also linked: {len(others)} other recording(s) at no higher score).")
            return _out("review", AcoustIDStatus.AMBIGUOUS, chosen,
                        "AcoustID also matches a different song at the same confidence.")
        if expected in {_hit_recording_id(r) for r in high}:
            return _out("review", AcoustIDStatus.AMBIGUOUS, high[0],
                        "Requested recording is not AcoustID's strongest match.")
        agreeing = [r for r in tier if _agrees(r)]
        if agreeing and len(agreeing) == len(tier):
            evidence = _equivalence(
                tier, expected=expected, expected_title=expected_title, expected_artist=expected_artist,
                expected_duration_ms=expected_duration_ms, expected_disambiguation=expected_disambiguation,
                embedded_recording_id=embedded_recording_id, file_duration_s=file_duration_s,
                disambiguation_fn=disambiguation_fn)
            if evidence["accepted"]:
                out = _out("accept", AcoustIDStatus.CONFIRMED, high[0],
                           "AcoustID names an equivalent MusicBrainz recording of the requested track "
                           f"(same artist, title and version; lengths within {evidence['duration_delta_s']}s); "
                           "accepted as the requested recording.")
                out["reason_code"] = "equivalent_recording"
            else:
                out = _out("review", AcoustIDStatus.CONFLICT, high[0],
                           "AcoustID identifies a different MusicBrainz recording of the same song "
                           f"(not auto-accepted: {', '.join(evidence['failed'])}).",
                           ["acoustid_recording_id_differs"])
            out["equivalence"] = evidence
            return out
        if agreeing:
            # #244 F2: a top tier that mixes the requested song with a
            # different one is ambiguous, never grounds to reject the audio.
            return _out("review", AcoustIDStatus.AMBIGUOUS, agreeing[0],
                        "AcoustID matches the requested song and a different song at the same confidence.",
                        ["acoustid_ambiguous"])
        return _out("reject", AcoustIDStatus.CONFLICT, high[0],
                    "AcoustID identified a different recording than the requested track.",
                    ["acoustid_metadata_conflict"])

    agreeing = [r for r in tier if _agrees(r)]
    if agreeing and len(agreeing) == len(tier):
        return _out("accept", AcoustIDStatus.CONFIRMED, agreeing[0],
                    "AcoustID fingerprint identifies the requested title and artist.")
    if agreeing:
        return _out("review", AcoustIDStatus.AMBIGUOUS, agreeing[0],
                    "AcoustID matches the requested track and a different song at the same confidence.")
    return _out("reject", AcoustIDStatus.CONFLICT, high[0],
                "AcoustID identified a different recording than the requested track.",
                ["acoustid_metadata_conflict"])


def _equivalence(tier: Sequence[Mapping[str, Any]], *, expected: str, expected_title: str,
                 expected_artist: str, expected_duration_ms: Any, expected_disambiguation: str,
                 embedded_recording_id: str, file_duration_s: Any,
                 disambiguation_fn: Optional[Callable[[str], Optional[str]]] = None) -> Dict[str, Any]:
    """Evidence for EQUIVALENT_RECORDING_RULE over the whole top tier. Every
    condition must hold for every top-tier recording; an unknown value fails
    its condition. Deterministic only: no AI input exists here.

    ``members`` has one entry per top-tier recording with its own values and
    its own ``failed`` codes; ``wanted_failed`` holds the codes that belong to
    the wanted recording or the file (unknown wanted length or artist, the
    file's length, a wanted-side marker, a conflicting embedded id); top-level
    ``failed`` is the union. The top-level matched_* fields describe the top
    member only."""
    top = tier[0]
    wanted_ms = _num(expected_duration_ms)
    wanted_s = _seconds(wanted_ms / 1000.0) if wanted_ms else None
    file_s = _seconds(file_duration_s)
    wanted_title = normalize_title(expected_title)
    wanted_failed: List[str] = []
    wanted_markers = set(recording_version_markers(expected_title, expected_disambiguation))
    if not wanted_title:
        _add(wanted_failed, "title_differs")
    if not expected_artist:
        _add(wanted_failed, "artist_unknown")
    if wanted_s is None:
        _add(wanted_failed, "duration_unknown")
    elif file_s is not None and abs(wanted_s - file_s) > DURATION_MATCH_SECONDS:
        _add(wanted_failed, "duration_differs")
    embedded = _norm_id(embedded_recording_id)
    if embedded and embedded != expected and embedded not in {_hit_recording_id(dict(r)) for r in tier}:
        _add(wanted_failed, "embedded_recording_id_conflicts")

    members: List[Dict[str, Any]] = []
    for row in tier:
        m_failed: List[str] = []
        if wanted_title and normalize_title(row.get("title")) != wanted_title:
            _add(m_failed, "title_differs")
        if expected_artist and normalize_artist(row.get("artist")) != normalize_artist(expected_artist):
            _add(m_failed, "artist_differs")
        if _hit_score(row) < EQUIVALENT_RECORDING_MIN_SCORE:
            _add(m_failed, "score_below_equivalence_threshold")
        m_markers = set(recording_version_markers(str(row.get("title") or ""), str(row.get("disambiguation") or ""),
                                                  row.get("release_group_secondary_types") or ()))
        m_markers |= set(release_group_title_markers(row.get("release_group_titles") or ()))
        matched_s = _seconds(row.get("recording_duration"))
        delta = abs(wanted_s - matched_s) if wanted_s is not None and matched_s is not None else None
        if matched_s is None:
            _add(m_failed, "duration_unknown")
        elif delta is not None and delta > DURATION_MATCH_SECONDS:
            _add(m_failed, "duration_differs")
        members.append({
            "recording_id": _hit_recording_id(dict(row)),
            "title": str(row.get("title") or ""),
            "artist": str(row.get("artist") or ""),
            "duration_s": matched_s,
            "duration_delta_s": round(delta, 3) if delta is not None else None,
            "score": round(_hit_score(dict(row)) / 100.0, 3),
            "version_markers": m_markers,
            "disambiguation": None,
            "failed": m_failed,
        })

    def _all_failed() -> List[str]:
        out: List[str] = []
        for code in [*wanted_failed, *(c for m in members for c in m["failed"])]:
            _add(out, code)
        return out

    def _mark_versions() -> None:
        if wanted_markers:
            _add(wanted_failed, "version_marker")
        for m in members:
            if m["version_markers"]:
                _add(m["failed"], "version_marker")

    _mark_versions()
    # MusicBrainz disambiguation (AcoustID does not return it): asked last, and
    # only when everything else holds, so a review case costs no lookup.
    # Unknown fails closed, like an unknown length.
    wanted_disambiguation: Optional[str] = None
    if not _all_failed():
        def _lookup(rid: str) -> Optional[str]:
            return disambiguation_fn(rid) if disambiguation_fn is not None else None
        wanted_disambiguation = _lookup(expected)
        if wanted_disambiguation is None:
            _add(wanted_failed, "disambiguation_unknown")
        else:
            wanted_markers |= set(recording_version_markers("", wanted_disambiguation))
        unknown = wanted_disambiguation is None
        for m in members:
            if unknown:
                break  # already disambiguation_unknown: no more MusicBrainz calls (outage cost)
            m["disambiguation"] = _lookup(m["recording_id"])
            if m["disambiguation"] is None:
                _add(m["failed"], "disambiguation_unknown")
                unknown = True
            else:
                m["version_markers"] |= set(recording_version_markers("", m["disambiguation"]))
        _mark_versions()
    for m in members:
        m["version_markers"] = sorted(m["version_markers"])
    failed = _all_failed()
    deltas = [m["duration_delta_s"] for m in members if m["duration_delta_s"] is not None]
    if wanted_s is not None and file_s is not None:
        deltas.append(round(abs(wanted_s - file_s), 3))
    markers = sorted(wanted_markers.union(*(m["version_markers"] for m in members)))
    return {
        "rule": EQUIVALENT_RECORDING_RULE,
        "accepted": not failed,
        "failed": failed,
        "wanted_failed": wanted_failed,
        "members": members,
        "wanted_recording_id": expected,
        "matched_recording_id": _hit_recording_id(dict(top)),
        "wanted_title": expected_title,
        "matched_title": str(top.get("title") or ""),
        "wanted_artist": expected_artist,
        "matched_artist": str(top.get("artist") or ""),
        "wanted_duration_s": round(wanted_s, 3) if wanted_s is not None else None,
        "matched_duration_s": _seconds(top.get("recording_duration")),
        "file_duration_s": file_s,
        "duration_delta_s": round(max(deltas), 3) if deltas else None,
        "duration_tolerance_s": DURATION_MATCH_SECONDS,
        "score": round(_hit_score(dict(top)) / 100.0, 3),
        "min_score": EQUIVALENT_RECORDING_MIN_SCORE / 100.0,
        "version_markers": markers,
        "wanted_version_markers": sorted(wanted_markers),
        "wanted_disambiguation": wanted_disambiguation,
        "embedded_recording_id": embedded,
    }


def best_recording_candidates(results: Iterable[RecordingMatchResult]) -> List[RecordingMatchResult]:
    """Order evaluated candidates for display: safe first, then by proof
    strength, then confidence. Ordering never changes any candidate's own
    eligibility."""
    rank = {"safe": 0, "review": 1, "none": 2, "conflict": 3}
    proof_rank = {
        RecordingIdentityProof.MULTI_SOURCE_DETERMINISTIC: 0,
        RecordingIdentityProof.EMBEDDED_RECORDING_ID: 1,
        RecordingIdentityProof.ACOUSTID_RECORDING_ID: 1,
        RecordingIdentityProof.TEXTUAL_SUPPORT: 2,
        RecordingIdentityProof.INSUFFICIENT: 3,
    }
    return sorted(
        results,
        key=lambda r: (rank.get(r.safety_key, 9), proof_rank[r.identity_proof], -r.confidence_score),
    )
