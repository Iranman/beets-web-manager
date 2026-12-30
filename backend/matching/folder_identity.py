"""Deterministic ranking and the Stage 2b auto-import decision for one
import folder that Beets skipped.

Pure: no I/O and no AI. ``backend.import_identity.identify_import_folder``
gathers the evidence (embedded IDs, per-file AcoustID, MusicBrainz releases,
one ``_folder_release_preflight`` per release) and calls these functions.

A release candidate ("evaluated release") is a dict::

    {"release_id", "release_group_id", "track_count", "sources": [...],
     "preflight": <compact preflight>, "matching_decision": <MatchingDecision.to_dict()>,
     "error": ""}

``matching_decision["action_allowed"]`` is ``can_auto_accept(VERIFIED_SUBSET)``
plus no conflicts and a resolved Release Group (see
``matching_contract.build_album_matching_decision``).
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from .track_alignment import _hit_recording_id, _hit_score, strong_only_agrees

#: Codes that block an unattended import outright (audit condition 3).
HARD_CONFLICTS = frozenset({
    "recording_id_conflict",
    "fingerprint_recording_id_conflict",
    "acoustid_conflict",
    "acoustid_ambiguous",
    "acoustid_mismatch",
    "artist_id_conflict",
    "release_group_conflict",
    "wrong_release_group",
    "embedded_release_group_conflict",
    "candidate_metadata_mixed",
    "symlinked_audio_file",
})

#: Checked by the import job after the pinned re-import, not here (condition 7).
POST_CONDITIONS = ("beets_strong_match", "single_new_album_with_release_group")

_CONFIRMED_SCORE = 80.0

#: Ambiguity margin on the canonical score (0..1). When another Release
#: Group scores within this distance of an otherwise acceptable candidate and
#: that candidate's local tracks are not all hard-proven (confirmed
#: fingerprint or embedded Recording ID), text/structure evidence cannot tell
#: the two apart: the candidate gets ``close_runner_up`` and goes to review.
CLOSE_RUNNER_UP_MARGIN = 0.05


def _s(value: Any) -> str:
    return str(value or "").strip().lower()


def confirmed_recording(hits: Optional[List[Dict[str, Any]]]) -> str:
    """The one recording a file's AcoustID hits confirm, or "".

    Same rule as the canonical evaluator: a hit scoring >= 80 with no other
    recording within 3 points of it. A weakly sourced hit neither confirms
    nor blocks on its own (``strong_only_agrees``)."""
    if not hits:
        return ""
    return strong_only_agrees(_confirmed_recording_for_hits, list(hits), "")


def _confirmed_recording_for_hits(hits: List[Dict[str, Any]]) -> str:
    high = sorted(
        ((_hit_recording_id(h), _hit_score(h)) for h in hits if isinstance(h, dict)),
        key=lambda row: (-row[1], row[0]),
    )
    high = [row for row in high if row[0] and row[1] >= _CONFIRMED_SCORE]
    if not high:
        return ""
    top, score = high[0]
    if any(rec != top and s >= score - 3.0 for rec, s in high[1:]):
        return ""
    return top


def file_conflicts(files: Iterable[Dict[str, Any]]) -> List[str]:
    """Folder-level conflicts that do not depend on a candidate.

    ``files`` rows: ``{"path", "mb_trackid", "acoustid_hits"}``. An embedded
    Recording ID that a confirmed fingerprint contradicts is a conflict
    between the two strongest evidence tiers; it is surfaced, never resolved.
    """
    out: List[str] = []
    for row in files:
        embedded = _s(row.get("mb_trackid"))
        fingerprint = confirmed_recording(row.get("acoustid_hits"))
        if embedded and fingerprint and embedded != fingerprint:
            out.append("fingerprint_recording_id_conflict")
            break
    return out


def _canonical(release: Dict[str, Any]) -> Dict[str, Any]:
    decision = release.get("matching_decision") or {}
    return ((decision.get("evidence") or {}).get("canonical_match") or {})


def release_conflicts(release: Dict[str, Any], embedded_release_groups: Iterable[str] = ()) -> List[str]:
    """Conflicts for one evaluated release, including evidence the
    preflight decision does not see (release-level AcoustID mismatch,
    embedded Release Group tags)."""
    decision = release.get("matching_decision") or {}
    codes = set(decision.get("conflicts") or [])
    if (release.get("preflight") or {}).get("acoustid_mismatch"):
        codes.add("acoustid_mismatch")
    embedded = {_s(rg) for rg in embedded_release_groups if _s(rg)}
    rgid = _s(release.get("release_group_id"))
    if embedded and rgid and rgid not in embedded:
        codes.add("embedded_release_group_conflict")
    return sorted(codes)


def track_proof(release: Dict[str, Any]) -> Tuple[int, int]:
    """(local tracks deterministically proven, local tracks total)."""
    canonical = _canonical(release)
    return int(canonical.get("local_tracks_verified") or 0), int(canonical.get("local_tracks_total") or 0)


def hard_proven(release: Dict[str, Any]) -> bool:
    """Every local track is proven by a confirmed fingerprint or an embedded
    Recording ID (not by metadata-slot or text evidence)."""
    canonical = _canonical(release)
    total = int(canonical.get("local_tracks_total") or 0)
    rows = (canonical.get("track_alignment") or {}).get("assignments") or []
    return total > 0 and sum(1 for row in rows if row.get("is_deterministic")) >= total


#: Editions whose total measured-vs-release duration mismatch differs by less
#: than this many seconds tie on duration fit (a few seconds of pressing/gap
#: variance is not a real difference). Duration is tier-4 structure evidence.
_EDITION_DURATION_TOLERANCE_S = 4.0


def _edition_duration_fit(canonical: Mapping[str, Any]) -> int:
    """Total measured-vs-release duration mismatch across this edition's matched
    tracks, in whole ``_EDITION_DURATION_TOLERANCE_S``-second buckets (lower is a
    better fit). 0 when no matched track carries a duration on both sides -- the
    local track lengths are a folder-level property shared by every edition, so
    within one Release Group either all tied editions have duration data or none
    do, which makes the absent-data case a clean no-op (every edition scores 0)."""
    rows = (canonical.get("track_alignment") or {}).get("assignments") or []
    total = 0.0
    for row in rows:
        delta = row.get("duration_delta")
        if row.get("status") == "matched" and delta is not None:
            total += abs(float(delta))
    return int(total // _EDITION_DURATION_TOLERANCE_S)


def _release_key(release: Dict[str, Any], folder_track_count: int,
                 edition_release_ids: Iterable[str] = ()) -> tuple:
    """Representative release inside one Release Group (condition 6): same
    track count first, then edition fit (tracklist alignment, then duration
    closeness), then a stable ID tiebreak.

    ``edition_release_ids`` (supporting edition-level evidence: barcode /
    catalogue number / ISRC the local files carry) and the tracklist/duration
    fit terms only break ties AFTER the track-count, ``action_allowed`` and
    hard-proof gates -- they pick which EDITION of an already-chosen Release
    Group to represent, and never change which Release Group wins, its score, or
    whether it is action_allowed. Fit is PRIMARY among the edition terms: an
    exact edition tag is honoured first, then the edition that best matches the
    folder's tracklist and track durations."""
    canonical = _canonical(release)
    verified, _ = track_proof(release)
    pre = release.get("preflight") or {}
    edition = {_s(r) for r in edition_release_ids if _s(r)}
    return (
        # ── acceptance gates (unchanged): never influenced by fit ──
        0 if int(release.get("track_count") or 0) == int(folder_track_count or -1) else 1,
        0 if (release.get("matching_decision") or {}).get("action_allowed") else 1,
        -verified,
        # ── edition selection, strictly below the gates ──
        1 if pre.get("acoustid_mismatch") else 0,                 # fingerprints name a sibling edition
        0 if _s(release.get("release_id")) in edition else 1,     # exact edition tag (#734)
        -int(canonical.get("target_tracks_matched") or 0),        # fit: tracklist alignment
        _edition_duration_fit(canonical),                         # fit: duration closeness
        -int(pre.get("acoustid_target_hits") or 0),
        -float(canonical.get("score") or 0.0),
        _s(release.get("release_id")),
    )


def rank_folder_candidates(releases: Iterable[Dict[str, Any]], folder_track_count: int,
                           embedded_release_groups: Iterable[str] = (),
                           edition_release_ids: Iterable[str] = ()) -> List[Dict[str, Any]]:
    """Group evaluated releases by Release Group, pick each group's
    representative release, and rank the groups deterministically:
    ``can_auto_accept`` first, then verified local tracks, then canonical
    score. Releases with no Release Group are dropped (no canonical album
    identity to offer).

    ``edition_release_ids`` (supporting edition-level evidence: MusicBrainz
    releases an exact barcode / catalogue number / ISRC on the local files
    names) ONLY influences which EDITION represents a Release Group (via
    ``_release_key``) and is surfaced per candidate as ``edition_match``. It
    never changes the Release Group ranking, acceptance or score below, so it
    can never change the canonical album identity.

    Returns ``[{release_group_id, representative_release_id,
    matching_decision, deterministic_rank, ai_rank, evidence}]``.
    """
    embedded = [rg for rg in embedded_release_groups]
    edition = {_s(r) for r in edition_release_ids if _s(r)}
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for release in releases:
        rgid = _s(release.get("release_group_id"))
        # Drop any release whose lookup errored. Both clauses are load-bearing:
        # a plain failed lookup carries no Release Group, but the "release has no
        # tracks" path in ``_folder_release_preflight`` reads a Release Group and
        # THEN errors, so an errored row MAY still carry a (stale, unusable) rgid
        # -- ``not release.get("error")`` is what keeps it out. Either way a
        # failed lookup never contributes a candidate, and inventing one for it
        # would be dishonest. The drop is NOT silent data loss: ``import_identity``
        # counts it as a failed lookup and it reaches the reviewer as
        # ``release_lookup_failed`` (``decide_auto_import`` refuses, the warning,
        # and the "could not be evaluated" review suggestion). Defect (a): never
        # let the surviving sibling of such a drop pose as the answer.
        if rgid and not release.get("error"):
            groups.setdefault(rgid, []).append(release)

    rows: List[Dict[str, Any]] = []
    for rgid, members in groups.items():
        members.sort(key=lambda r: _release_key(r, folder_track_count, edition))
        rep = members[0]
        conflicts = release_conflicts(rep, embedded)
        verified, total = track_proof(rep)
        decision = rep.get("matching_decision") or {}
        rows.append({
            "_score": float(_canonical(rep).get("score") or 0.0),
            "_hard_proven": hard_proven(rep),
            "release_group_id": rgid,
            "representative_release_id": _s(rep.get("release_id")),
            "matching_decision": decision,
            "deterministic_rank": 0,
            "ai_rank": None,
            "evidence": {
                "sources": sorted({src for m in members for src in (m.get("sources") or [])}),
                "conflicts": conflicts,
                "action_allowed": bool(decision.get("action_allowed")) and not conflicts,
                "review_reasons": [],
                "local_tracks_verified": verified,
                "local_tracks_total": total,
                "any_track_proof": any(track_proof(m)[0] > 0 for m in members),
                "edition_match": sorted({_s(m.get("release_id")) for m in members
                                         if _s(m.get("release_id")) in edition}),
                "preflight": rep.get("preflight") or {},
                "releases_evaluated": [
                    {"release_id": _s(m.get("release_id")), "track_count": int(m.get("track_count") or 0),
                     "action_allowed": bool((m.get("matching_decision") or {}).get("action_allowed")),
                     "local_tracks_verified": track_proof(m)[0]}
                    for m in members
                ],
            },
        })

    # Near-tie: an acceptable candidate without hard per-track proof loses
    # automation when any other Release Group scores within the margin.
    for row in rows:
        if row["evidence"]["action_allowed"] and not row["_hard_proven"] and any(
                other["_score"] >= row["_score"] - CLOSE_RUNNER_UP_MARGIN for other in rows if other is not row):
            row["evidence"]["action_allowed"] = False
            row["evidence"]["review_reasons"].append("close_runner_up")

    rows.sort(key=lambda r: (
        0 if r["evidence"]["action_allowed"] else 1,
        -r["evidence"]["local_tracks_verified"],
        -r["_score"],
        r["release_group_id"],
    ))
    for row in rows:
        del row["_score"], row["_hard_proven"]
    for index, row in enumerate(rows, start=1):
        row["deterministic_rank"] = index
    return rows


def could_be_folder_identity(coverage: int, audio_count: int) -> bool:
    """Competing-proof threshold: a Release Group other than the winner can
    plausibly be the folder's identity when it covers at least half of the
    folder's audio files. A group sharing fewer (a single, a compilation
    track) is not evidence against the winner, because the winner itself must
    prove every file."""
    return coverage > 0 and 2 * coverage >= audio_count


def decide_auto_import(candidates: List[Dict[str, Any]], *, skip_reason: str,
                       audio_count: int, folder_conflicts: Iterable[str] = (),
                       fingerprint_groups: Mapping[str, int] = None, unconfirmed_files: Optional[int] = None,
                       failed_lookups: int = 0, embedded_releases: Iterable[str] = ()) -> Dict[str, Any]:
    """Stage 2b: may Web Manager re-import this folder pinned to one release?

    Eligible only when every condition holds (audit conditions 1-6;
    condition 7 is ``POST_CONDITIONS``, checked by the import job):

    1. exactly one Release Group passes ``can_auto_accept(VERIFIED_SUBSET)``;
    2. no other Release Group could plausibly be the folder's identity
       (``could_be_folder_identity``). Its coverage is the larger of its best
       evaluated release's proven tracks and the number of files whose
       confirmed fingerprint names it (`fingerprint_groups`, {group: files}).
       A fingerprint-indicated group that was never evaluated counts as
       covering its fingerprint files plus every file without a confirmed
       fingerprint (`unconfirmed_files`; unknown means all files). Any release
       lookup that went unanswered (`failed_lookups`) and any embedded Release
       ID that was not evaluated (`embedded_releases`) is unknown evidence
       and blocks;
    3. no hard conflict (folder-level or on the chosen candidate);
    4. every local audio file is proven (fingerprint CONFIRMED or embedded
       Recording ID matched);
    5. the skip reason was not ``duplicate``;
    6. a representative release was chosen deterministically.

    AI never feeds this decision.
    """
    reasons: List[str] = []
    folder_conflicts = sorted(set(folder_conflicts))
    if _s(skip_reason) == "duplicate":
        reasons.append("skip_reason_duplicate")
    hard_folder = [c for c in folder_conflicts if c in HARD_CONFLICTS]
    if hard_folder:
        reasons.append("folder_conflict:" + ",".join(hard_folder))
    if failed_lookups:
        reasons.append(f"release_lookup_failed:{failed_lookups}")
    evaluated = {r["release_id"] for c in candidates for r in c["evidence"]["releases_evaluated"]}
    if {_s(r) for r in embedded_releases} - {""} - evaluated:
        reasons.append("embedded_release_not_evaluated")
    fingerprint_groups = {g: n for g, n in (fingerprint_groups or {}).items() if g}
    unconfirmed = audio_count if unconfirmed_files is None else unconfirmed_files
    candidate_groups = {c["release_group_id"] for c in candidates}
    if any(could_be_folder_identity(n + unconfirmed, audio_count)
           for g, n in fingerprint_groups.items() if g not in candidate_groups):
        reasons.append("fingerprint_group_not_evaluated")

    accepted = [c for c in candidates if c["evidence"]["action_allowed"]]
    chosen = accepted[0] if len(accepted) == 1 else None
    if not candidates:
        reasons.append("no_candidates")
    elif not accepted:
        reasons.append("no_release_group_verified")
        if any("close_runner_up" in c["evidence"]["review_reasons"] for c in candidates):
            reasons.append("close_runner_up")
    elif len(accepted) > 1:
        reasons.append("multiple_release_groups_verified")

    if chosen is not None:
        def coverage(c: Dict[str, Any]) -> int:
            best = max((r["local_tracks_verified"] for r in c["evidence"]["releases_evaluated"]), default=0)
            return max(best, fingerprint_groups.get(c["release_group_id"], 0))
        if any(could_be_folder_identity(coverage(c), audio_count) for c in candidates if c is not chosen):
            reasons.append("other_release_group_has_track_proof")
        hard = [c for c in chosen["evidence"]["conflicts"] if c in HARD_CONFLICTS]
        if hard:
            reasons.append("candidate_conflict:" + ",".join(hard))
        verified, total = chosen["evidence"]["local_tracks_verified"], chosen["evidence"]["local_tracks_total"]
        if not audio_count or total != audio_count or verified != total:
            reasons.append(f"files_not_all_proven:{verified}/{audio_count}")
        if not chosen["representative_release_id"]:
            reasons.append("no_representative_release")

    eligible = chosen is not None and not reasons
    return {
        "eligible": eligible,
        "release_group_id": chosen["release_group_id"] if eligible else "",
        "release_id": chosen["representative_release_id"] if eligible else "",
        "reasons": reasons,
        "post_conditions": list(POST_CONDITIONS),
    }
