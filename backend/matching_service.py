"""Application adapters over backend.matching: preflight and album/track alignment (ARCH-001).

No new matching policy lives here; final decisions stay in backend.matching.
"""

from __future__ import annotations

import backend.provider_boundary as provider_boundary
import copy, difflib, json, math, os, re, threading, time
import urllib.error
import urllib.parse
from backend.library_paths import is_file_present
from backend.matching import AcoustIDStatus, album_track_score as _canonical_album_track_score, best_album_track_match as _canonical_best_album_track_match, normalize_artist as _canonical_normalize_artist, similarity as _canonical_similarity, track_feature_variants as _canonical_track_feature_variants, track_parenthetical_alias_variants as _canonical_track_parenthetical_alias_variants
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from backend.app_runtime import _app_logger, AUDIO_EXT, DOWNLOADS_ROOT, MUSIC_ROOT, _MB_RELEASE_TRACKLIST_CACHE, _MB_RELEASE_TRACKLIST_CACHE_DIR, _MB_RELEASE_TRACKLIST_CACHE_LOCK, _MB_RELEASE_TRACKLIST_CACHE_TTL, _MB_RELEASE_TRACKLIST_DISK_CACHE_TTL, _MB_TRACK_PREFLIGHT_MATCH_THRESHOLD, _MB_TRACK_REPAIR_MATCH_THRESHOLD, _MB_UUID_RE, _is_valid_mb_uuid, _s, _ur
from backend.app_runtime import _path_is_under, _redact_security_text, _safe_inventory_error_message
from backend.album_match import build_album_match_plan
from backend.matching.recording import version_markers as _version_markers
from backend.matching.track_alignment import summarize_mb_track_alignment
from backend.matching_contract import build_album_matching_decision
from backend.title_normalize import restore_time_colon_title as _restore_time_colon_title
from helpers_mb import _resolve_release_group_to_release, acoustid_api_key
from backend.beets_adapter import BeetsAdapter, BeetsUnavailableError, beets_adapter
import backend.composite_workflows as composite_workflows
from backend.library_cache import library_cache
from backend.acoustid_service import _acoustid_lookup_cached_outcome, _acoustid_multi_file,_album_item_abs_path, _album_track_fingerprint_check, _album_track_norm, _normalize_albumartist, embedded_identity_map_for_folder
from backend.artwork_service import _get_album_item_dir
from backend.slskd import original_download_names_for_folder
from backend.slskd_service import _slskd_title_guess_from_name, _slskd_track_numbers_from_name, _strip_track_filename_id_suffix
from backend.plex_service import _trigger_plex_refresh

# ── ARCH-001 extracted code ──


def _preflight_match_ratio(preflight: Optional[Dict[str, Any]]) -> float:
    if not preflight:
        return 0.0
    return float(preflight.get("matches") or 0) / max(1, int(preflight.get("expected") or 0))


def _preflight_oversized_subset_complete(preflight: Dict[str, Any]) -> bool:
    """True when a small source folder cleanly matches part of an oversized MB release."""
    preflight = preflight or {}
    audio_count = int(preflight.get("audio_count") or 0)
    expected = int(preflight.get("expected") or 0)
    matches = int(preflight.get("matches") or 0)
    if audio_count < 6 or expected <= audio_count + max(3, audio_count // 2):
        return False
    if not bool(preflight.get("artist_ok", True)):
        return False
    # A missing-track fill proven per recording is bound to the existing
    # album's own release; never swap it for a source-sized edition.
    if (preflight.get("missing_track_proof") or {}).get("ok"):
        return False
    # SEC-002 Wave 14: this is an independent tracklist-ratio heuristic that
    # callers (_resolve_album_release_for_import's _source_accepts_release/
    # _same_group_source_sized_release) use to accept a release candidate
    # WITHOUT checking preflight["ok"] at all -- so it must not itself
    # become a way to bypass the shared MatchingDecision authority. When a
    # matching_decision was computed and explicitly marks the candidate
    # action_allowed=False (unresolved Release Group ID, identity
    # conflict, ...), an oversized-subset track-count match alone is not
    # sufficient.
    matching_decision = preflight.get("matching_decision")
    if isinstance(matching_decision, dict) and matching_decision and not matching_decision.get("action_allowed", True):
        return False
    return matches >= min(audio_count, max(6, int(math.ceil(audio_count * 0.90))))


def _preflight_oversized_subset_summary(preflight: Optional[Dict[str, Any]]) -> str:
    preflight = preflight or {}
    audio_count = int(preflight.get("audio_count") or 0)
    expected = int(preflight.get("expected") or 0)
    matches = int(preflight.get("matches") or 0)
    release_title = _s(preflight.get("release_title")).strip()
    release_artist = _s(preflight.get("release_artist")).strip()
    release_name = " - ".join([v for v in (release_artist, release_title) if v])
    label = f" ({release_name})" if release_name else ""
    return (
        f"MusicBrainz release{label} looks like an oversized edition: "
        f"{matches}/{audio_count or '?'} local source track(s) matched, "
        f"but the release has {expected or '?'} track(s)."
    )


def _preflight_tracklist_gate_ok(matches: int, min_required: int,
                                 artist_gate: bool, too_many_extras: bool,
                                 oversized_subset: bool) -> bool:
    """Shared pass/fail gate for selected MusicBrainz release preflight."""
    if not artist_gate or too_many_extras:
        return False
    return bool(oversized_subset) or int(matches or 0) >= int(min_required or 0)


#: Stable machine-readable codes for an import the resolver refused. The value
#: says whether the refusal is specific to the downloaded candidate (another
#: peer's copy may pass) or not (every candidate would be refused the same
#: way). Carried as ``[reason_code=<code>]`` in the job error, and as
#: ``refusal_reason_code`` in the review evidence.
IMPORT_REFUSAL_REASONS: Dict[str, bool] = {
    "release_unresolved": True,          # generic refusal, no missing-track proof applied
    "missing_track_scope": False,        # not a missing-track fill of the existing album's own release
    "local_scan_unavailable": False,     # the folder could not be read locally
    "acoustid_unavailable": False,       # AcoustID not configured, key rejected, down, rate limited, fpcalc missing
    "file_unfingerprintable": True,      # a file could not be fingerprinted (corrupt, too short, fpcalc timed out)
    "file_unverified": True,             # a file has no confirmed recording (no result, low score, ambiguous)
    "recording_not_on_release": True,    # a file confirms a recording that is not on the target release
    "track_not_requested": True,         # a file maps to a release track that was not requested
    "duplicate_track": True,             # two files, or a file and the album, hold the same recording
    "identity_conflict": True,           # the canonical evaluator found a conflict or refused the proof
    "duration_conflict": True,           # an AcoustID-proven file's length disagrees with the expected recording (likely a truncated/wrong copy; another peer's may match)
    # #428: Beets skipped the confirmed import (plugin ``skipped[].reason``).
    "beets_no_strong_match": True,       # this copy's tags/lengths are too far from the pinned release
    "beets_no_candidates": False,        # the lookup of the pinned release returned nothing (outage, bad ID)
    "beets_duplicate": False,            # the release is already in the library (duplicate_action=skip)
    # #444: an import_task_before_choice listener (e.g. badfiles with
    # import_action_on_error: skip) vetoed THIS copy -- a copy-specific refusal,
    # so acquisition tries another peer/source (same class as no_strong_match).
    "beets_plugin_skip": True,
    # ADR 0008: the webmanager plugin held the import because the album's artist
    # folder ($canonical_artist) did not resolve. Not about this copy.
    "beets_canonical_artist_unresolved": False,
}
#: The plugin's skip reason -> its IMPORT_REFUSAL_REASONS code (#428).
BEETS_SKIP_REASON_CODES: Dict[str, str] = {
    "no_strong_match": "beets_no_strong_match",
    "no_candidates": "beets_no_candidates",
    "duplicate": "beets_duplicate",
    "plugin_skip": "beets_plugin_skip",  # #444: a before_choice veto of this copy
    "canonical_artist_unresolved": "beets_canonical_artist_unresolved",  # ADR 0008
}
#: A missing-track fill imported but its merge into the existing album did not
#: complete. Terminal for the whole acquisition: every further peer or direct
#: source would import again and leave another partial album row (#432 B2).
#: Not a resolver refusal, so not in IMPORT_REFUSAL_REASONS.
EXISTING_ALBUM_MERGE_FAILED = "existing_album_merge_failed"
#: The fixed start of that job error; import_service raises it verbatim.
EXISTING_ALBUM_MERGE_FAILED_MESSAGE = (
    "Could not merge the imported track(s) into the existing album "
    f"[reason_code={EXISTING_ALBUM_MERGE_FAILED}]")
# Anchored to the start of the fixed import_service messages: peer-controlled
# text (Soulseek filenames) can appear later in other import errors and must
# not be able to inject a code.
_REFUSAL_CODE_RE = re.compile(
    r"(?:import job failed: )?(?:ERROR: )?(?:"
    r"Could not resolve a MusicBrainz release ID for import \[reason_code=([a-z_]+)\]"
    r"|Could not merge the imported track\(s\) into the existing album \[reason_code=(existing_album_merge_failed)\]"
    r"|Beets could not confidently match this source to the selected MusicBrainz release "
    r"\[reason_code=(beets_[a-z_]+)\]"
    r"|The album's artist folder could not be verified from its MusicBrainz artist ID \([a-z_]+\) "
    r"\[reason_code=(beets_canonical_artist_unresolved)\]"
    r")"
)


def import_refusal_reason_code(message: Any) -> str:
    """The reason code in a refused import's error text ("" when none)."""
    match = _REFUSAL_CODE_RE.match(_s(message))
    if not match:
        return ""
    if match.group(2):
        return EXISTING_ALBUM_MERGE_FAILED
    code = match.group(1) or match.group(3) or match.group(4)
    return code if code in IMPORT_REFUSAL_REASONS else ""


def _tied_rid(hit: Dict[str, Any]) -> str:
    return _s(hit.get("recording_id") or hit.get("mb_recording_id") or hit.get("mb_trackid")).strip().lower()


def _tied_markers(title: str, disambiguation: str = "") -> set:
    from backend.matching.recording import recording_version_markers
    return set(_version_markers(title)) | set(recording_version_markers(title, disambiguation))


# ponytail: presentation suffixes of video/stream titles only; anything else
# in brackets stays part of the title (and so blocks an exact name).
_TIED_PRESENTATION_RE = re.compile(
    r"\s*[(\[]\s*(?:official\s+)?(?:music\s+|lyric\s+)?(?:audio|video|lyrics|visuali[sz]er|hd|hq|4k)\s*[)\]]\s*$",
    re.IGNORECASE)
_TIED_TRACKNO_RE = re.compile(r"^\s*(?:\d{1,2}\s*[-_. ]+\s*)?\d{1,3}\s*[-_. ]+")
_TIED_REQUEST_PREFIX_RE = re.compile(r"^\s*(?:\d{3}|\d{1,2}\s*-\s*\d{1,3})\s+")


def _tied_independent_titles(path: str, original_name: str) -> List[str]:
    """The file's own title as its SOURCE named it, never as we did. Only two
    names qualify: the slskd sidecar's original (pre-rename) name, and the
    source tail of a yt-dlp/SoundCloud name ("<NN-NN> <requested title> -
    <source title>"; the requested part is ours). Any other on-disk name may be
    our staging rename ("NN <target>", whose sidecar write is best effort), so
    it counts for nothing and the tie goes to Review. Variants: the whole text
    and its last " - " segment, without presentation suffixes."""
    if original_name:
        stem = _TIED_TRACKNO_RE.sub("", Path(_s(original_name)).stem)
    else:
        stem = Path(_s(path)).stem
        if not (_TIED_REQUEST_PREFIX_RE.match(stem) and " - " in stem):
            return []
        stem = stem.split(" - ", 1)[1]
    out: List[str] = []
    for text in (stem, stem.rsplit(" - ", 1)[-1]):
        text = _TIED_PRESENTATION_RE.sub("", text).strip()
        if text and text not in out:
            out.append(text)
    return out


def _tied_mislink_proof(hits: List[Dict[str, Any]], mb_tracks: List[Dict[str, Any]], release_recordings: set,
                        release_artist: str, *, independent_titles: List[str], other_titles: List[str],
                        file_duration_s: float,
                        why: Optional[List[str]] = None) -> Optional[Tuple[Dict[str, Any], set]]:
    """Missing-track proof only. AcoustID links one fingerprint to every
    recording anyone submitted for it, so the requested recording can share
    the top score with mislinked ones (Al Green "I Can't Get Next to You" also
    linked to "Take Me to the River"). The download verifier accepts that;
    full-album alignment stays strict. This ALLOWLIST sets the ties aside only
    on positive corroboration of the target; anything short of it is Review:

    * exactly one release track holds the top score (>= the AcoustID floor);
      every tied recording is off the release, titled, and carries the target's
      version markers (title + MB disambiguation); the strong hits alone must
      agree (a weakly sourced target never confirms);
    * the file's own independent title (_tied_independent_titles: never the
      staged name, never the embedded title we stamp at download) names the
      target exactly (normalize_title); no local title, embedded included,
      names a tie;
    * the measured file length is within DURATION_MATCH_SECONDS of the target;
    * a tie by another artist whose core title is the target's (a cover or a
      "feat." variant) is refused;
    * a tie with the target's exact title is set aside only when it passes the
      canonical equivalence rule (artist, length, score, MusicBrainz
      disambiguation; unknown fails closed).
    Returns (track, the tied recording IDs set aside) or None; ``why`` (when
    given) gets the check that refused, for the Review row and the job log."""
    import helpers_mb  # late lookup: tests patch mb_recording_disambiguation
    from backend.matching import normalize_title
    from backend.matching.normalize import normalize_track_title_for_matching as _core
    from backend.matching.recording import (ACOUSTID_MIN_SCORE, ARTIST_STRONG, DURATION_MATCH_SECONDS,
                                            _equivalence)
    from backend.matching.track_alignment import _hit_score, strong_only_agrees
    by_rid = {_s(t.get("mb_trackid")).strip().lower(): t for t in mb_tracks if t.get("mb_trackid")}
    own = {normalize_title(t) for t in independent_titles} - {""}
    every_local = own | ({normalize_title(t) for t in other_titles} - {""})
    notes: List[str] = []

    def no(reason: str) -> None:
        notes.append(reason)
        return None

    def run(rows):
        high = sorted(((r, _hit_score(r)) for r in rows if _tied_rid(r) and _hit_score(r) >= ACOUSTID_MIN_SCORE),
                      key=lambda pair: -pair[1])
        if not high:
            return no("no AcoustID hit at or above the score floor")
        top = high[0][1]
        tier = [r for r, sc in high if sc >= top - 3.0]
        on_release = {_tied_rid(r) for r in tier if _tied_rid(r) in release_recordings}
        targets = [r for r, sc in high if sc >= top and _tied_rid(r) in release_recordings]
        if len(on_release) != 1 or len({_tied_rid(r) for r in targets}) != 1:
            return no(f"{len(on_release)} release track(s) in the top tier, {len(targets)} at the top score")
        target_rid = _tied_rid(targets[0])
        track = by_rid[target_rid]
        want_title = _s(track.get("title"))
        want_key = normalize_title(want_title)
        want_ms = float(track.get("duration_ms") or 0)
        if want_key not in own:
            return no(f"the file's own title {sorted(own)} does not name {want_title!r}")
        if not (want_ms and file_duration_s
                and abs(want_ms / 1000.0 - float(file_duration_s)) <= DURATION_MATCH_SECONDS):
            return no(f"file length {float(file_duration_s or 0):.1f}s vs MusicBrainz "
                      f"{want_ms / 1000.0:.1f}s (tolerance {DURATION_MATCH_SECONDS:.0f}s)")
        want_markers = _tied_markers(want_title, _s(track.get("disambiguation")))
        mislinks = set()
        for r in tier:
            rid = _tied_rid(r)
            if rid in on_release:
                continue
            title = _s(r.get("title")).strip()
            key = normalize_title(title)
            if not key or _tied_markers(title, _s(r.get("disambiguation"))) != want_markers:
                return no(f"tied recording {rid} {title!r} is untitled or another version")
            if key != want_key and key in every_local:
                return no(f"the file itself names the tied recording {title!r}")
            artist = _s(r.get("artist")).strip()
            same_artist = bool(artist) and _canonical_similarity(artist, release_artist) >= ARTIST_STRONG
            if not same_artist and _core(title) == _core(want_title):
                return no(f"tied recording {rid} is the same song by {artist or 'another artist'} (a cover or variant)")
            if key == want_key:
                eq = _equivalence([r], expected=target_rid, expected_title=want_title,
                                  expected_artist=release_artist, expected_duration_ms=want_ms,
                                  expected_disambiguation=_s(track.get("disambiguation")),
                                  embedded_recording_id="", file_duration_s=file_duration_s,
                                  disambiguation_fn=helpers_mb.mb_recording_disambiguation)
                if not eq["accepted"]:
                    return no(f"same-title tied recording {rid} is not proven equivalent "
                              f"({', '.join(eq.get('failed') or []) or 'unknown'})")
            mislinks.add(rid)
        return track, mislinks

    full = run(list(hits))
    # A weakly sourced recording can neither confirm the target nor be the
    # only reason it is confirmed: the strong hits must name the same track.
    lean = strong_only_agrees(run, list(hits), None, key=lambda v: v[0].get("mb_trackid") if v else None)
    if full and not lean:
        no("the strongly sourced AcoustID links alone do not confirm the target")
    elif full and not full[1]:
        no("no tied recording to set aside")
    if not (full and lean) or not full[1]:
        if why is not None and notes:
            why.append(notes[0] if not (full and not lean) else notes[-1])
        return None
    return full


def _missing_track_recording_proof(file_hits: List[Tuple[str, Optional[List[Dict[str, Any]]]]], *,
                                   mb_tracks: List[Dict[str, Any]],
                                   wanted_tracks: List[Dict[str, Any]],
                                   existing_recordings: set,
                                   album_row: Optional[Dict[str, Any]],
                                   release_id: str,
                                   release_group_id: str,
                                   release_title: str = "",
                                   release_artist: str = "",
                                   release_artist_id: str = "",
                                   unfingerprintable: Optional[set] = None,
                                   file_durations: Optional[Dict[str, float]] = None,
                                   file_original_names: Optional[Dict[str, str]] = None,
                                   file_embedded_ids: Optional[Dict[str, Dict[str, str]]] = None) -> Dict[str, Any]:
    """Full per-track proof for a missing-track fill of an existing album.

    Accepts a file as proven either by a confirmed AcoustID recording of the
    target release, OR -- for a genuine AcoustID NO_RESULT file -- as a
    DETERMINISTIC_METADATA_SLOT (ADR-0007): the shared contract's alignment
    proves it fills one requested missing slot on exact title + position +
    duration (``file_durations`` supplies the measured seconds) with a
    validated Release Group and matching artist. The slot criteria are NOT
    re-decided here; the proof path agrees with the contract's
    ``action_allowed`` (VERIFIED_SUBSET), never a second looser definition, and
    never authorizes a FULL_RELEASE. UNAVAILABLE/CONFLICT/AMBIGUOUS files are
    still refused. In every accepted case the track must have been requested,
    held only once, and the canonical evaluator must authorize the files.
    Anything else returns ok=False with a code from IMPORT_REFUSAL_REASONS."""
    from backend.matching import AcoustIDStatus as _Status, acoustid_evidence_from_hits
    from backend.slskd_service import _wanted_track_key

    out: Dict[str, Any] = {"ok": False, "reason_code": "", "files": [], "matching_decision": {}}

    def _fail(code: str) -> Dict[str, Any]:
        out["reason_code"] = code
        return out

    def _refuse_file(code: str, path: str, hits: Optional[List[Dict[str, Any]]], measured: float,
                     detail: str) -> Dict[str, Any]:
        # What the Review row and the job log show: the file, its measured
        # length, the AcoustID links it got and the check that refused it.
        out["refused_file"] = {
            "file": Path(_s(path)).name, "measured_length_s": round(float(measured or 0.0), 1),
            "detail": detail,
            "acoustid_hits": [{"recording_id": _tied_rid(h), "title": _s(h.get("title")),
                               "artist": _s(h.get("artist")), "score": h.get("score"),
                               "sources": h.get("sources"), "weak_sources": bool(h.get("weak_sources"))}
                              for h in (hits or [])[:10] if isinstance(h, dict)],
        }
        return _fail(code)

    album_row = album_row or {}
    album_rgid = _s(album_row.get("mb_releasegroupid")).strip().lower()
    album_rid = _s(album_row.get("mb_albumid")).strip().lower()
    rid = _s(release_id).strip().lower()
    if not (album_rgid and album_rid and album_rid == rid
            and album_rgid == _s(release_group_id).strip().lower() and wanted_tracks):
        return _fail("missing_track_scope")
    if not file_hits:
        return _fail("local_scan_unavailable")
    unanswered = [path for path, hits in file_hits if hits is None]
    if unanswered:
        # A provider-side failure (any file) outranks a per-file one: it would
        # refuse every candidate the same way.
        per_file = set(unfingerprintable or ())
        return _fail("file_unfingerprintable" if all(p in per_file for p in unanswered)
                     else "acoustid_unavailable")

    file_durations = file_durations or {}
    file_original_names = file_original_names or {}
    # Option C double-corroborate (USER-chosen gate): per staged path, the
    # ORIGINAL pre-rename download basename (file_original_names) and the file's
    # EMBEDDED MB tags (file_embedded_ids, keyed by the pinned contract field
    # names {"title","mb_releasegroupid","mb_albumartistid","mb_artistid",
    # "mb_recording_id","track","disc"}).
    # Both halves must independently corroborate the target title, and the
    # embedded Release-Group + artist MBID must be PRESENT and match, or the
    # slot fails closed to review. A fresh download with no readable MB tags
    # ({} here) therefore goes to manual review -- the intended safe behavior --
    # and the F7 guard in backend.matching.evidence catches a contradicting
    # embedded RG/artist as a hard conflict.
    file_embedded_ids = file_embedded_ids or {}
    wanted_keys = {_wanted_track_key(t) for t in wanted_tracks}
    # The release's own recordings: a tie with one of them stays ambiguous
    # (see _tied_mislink_proof).
    release_recordings = {_s(t.get("mb_trackid")).strip().lower() for t in mb_tracks if t.get("mb_trackid")}
    used = set(existing_recordings)
    rows: List[Dict[str, Any]] = []
    # NO_RESULT files whose slot is resolved by the shared contract's own
    # alignment below (ADR-0007), not re-decided here: {row_index: path}.
    slot_pending: Dict[int, str] = {}
    for path, hits in file_hits:
        original_name = _s(file_original_names.get(_s(path))).strip()
        embedded = file_embedded_ids.get(_s(path)) or {}
        # F1-POSITION: disc/track come from evidence INDEPENDENT of the staged
        # filename (embedded tags + ORIGINAL download name), never from the
        # circular staged name the system renamed to the target slot. A file with
        # no independent position carries track 0 -> position_match is False ->
        # the NO_RESULT slot cannot corroborate position and goes to review.
        disc, num, _pos_ok = _independent_slot_position(original_name, embedded)
        # The row ``title`` is the staged/renamed-name guess used only for
        # alignment (which target slot this file maps to). The STRICT Option C
        # title gate never reads it: it reads ``original_name`` (the pre-rename
        # download name) and ``embedded_title`` instead, because the staged name
        # was set by the system to the target and is circular.
        row: Dict[str, Any] = {"title": _slskd_title_guess_from_name(Path(path).name) or Path(path).stem,
                               "path": path, "disc": disc, "track": num, "acoustid_hits": hits}
        measured = float(file_durations.get(_s(path)) or 0.0)
        if measured > 0:
            row["length"] = measured
        if original_name:
            row["original_name"] = original_name
        if _s(embedded.get("title")).strip():
            row["embedded_title"] = _s(embedded.get("title")).strip()
        if _s(embedded.get("mb_releasegroupid")).strip():
            row["embedded_release_group_id"] = _s(embedded.get("mb_releasegroupid")).strip().lower()
        emb_artist = _s(embedded.get("mb_albumartistid") or embedded.get("mb_artistid")).strip()
        if emb_artist:
            row["embedded_artist_id"] = emb_artist.lower()
        # F1-RECID: the embedded RECORDING MBID is top-tier identity evidence.
        # Threading it onto the local row lets the EXISTING recording_id_conflict
        # in track_alignment fire: an embedded recording id that contradicts the
        # target recording is a conflict, which blocks is_deterministic_metadata_slot
        # (``not self.conflicts``) and sends the file to review (ADR-0007 req-5).
        emb_recording = _s(embedded.get("mb_recording_id") or embedded.get("mb_trackid")).strip().lower()
        if emb_recording:
            row["recording_id"] = emb_recording
        statuses = [(t, acoustid_evidence_from_hits(hits, t.get("mb_trackid"))) for t in mb_tracks if t.get("mb_trackid")]
        confirmed = [t for t, ev in statuses if ev.confirmed]
        why: List[str] = []
        tied = None if confirmed or not hits else _tied_mislink_proof(
            hits, mb_tracks, release_recordings, release_artist,
            independent_titles=_tied_independent_titles(path, original_name),
            # The embedded title is stamped from the requested title at
            # download, so it can only refuse (name a tie), never corroborate.
            other_titles=[_s(row.get("embedded_title"))],
            file_duration_s=measured, why=why)
        if tied:
            # Confirmed with the tolerated mislinks set aside; the evaluator
            # below sees only the remaining hits, and the evidence is kept.
            track, mislinks = tied
            confirmed = [track]
            row["acoustid_hits"] = [h for h in hits if _tied_rid(h) not in mislinks]
        if not confirmed:
            # A genuine answered-empty AcoustID lookup (NO_RESULT, hits == [])
            # may still fill its slot on deterministic metadata; defer it to the
            # contract's slot authority. A non-empty but unconfirmed answer is
            # AMBIGUOUS or an off-release CONFLICT -- never a slot -- and is
            # refused here exactly as before (and UNAVAILABLE never reaches this
            # loop; it was failed above as unanswered).
            if not hits:
                rows.append(row)
                slot_pending[len(rows) - 1] = path
                continue
            off_release = (not any(ev.status == _Status.AMBIGUOUS for _t, ev in statuses)
                           and acoustid_evidence_from_hits(hits, "").status == _Status.CONFLICT)
            return _refuse_file("recording_not_on_release" if off_release else "file_unverified", path, hits,
                                measured, why[0] if why else (
                                    "AcoustID names a recording that is not on this release" if off_release
                                    else "AcoustID does not confirm one requested recording"))
        requested = [t for t in confirmed
                     if ("mbid", t["mb_trackid"]) in wanted_keys
                     or ("pos", int(t.get("disc") or 1), int(t.get("track") or 0)) in wanted_keys]
        if not requested:
            return _fail("track_not_requested")
        track = requested[0]
        if track["mb_trackid"] in used:
            return _fail("duplicate_track")
        used.add(track["mb_trackid"])
        entry = {"path": path, "recording_id": track["mb_trackid"],
                 "disc": int(track.get("disc") or 1), "track": int(track.get("track") or 0)}
        if tied:
            entry["tied_mislinks"] = sorted(tied[1])
        out["files"].append(entry)
        rows.append(row)

    decision = build_album_matching_decision(
        current={"album": _s(album_row.get("album")), "albumartist": _s(album_row.get("albumartist")),
                 "mb_releasegroupid": album_rgid},
        candidate={"mb_releasegroupid": release_group_id, "mb_albumid": rid,
                   "album": release_title, "artist": release_artist,
                   "mb_albumartistid": release_artist_id},
        items=rows,
        mb_tracks=mb_tracks,
    ).to_dict()
    out["matching_decision"] = decision

    # Resolve each deferred NO_RESULT file from the contract's OWN alignment --
    # the single slot definition. It counts only when its assignment is a
    # deterministic_metadata_slot (exact title + position + duration tolerance +
    # NO_RESULT, enforced in backend.matching), maps to a requested missing
    # track, and that recording is not already held.
    assignments = (((decision.get("evidence") or {}).get("canonical_match") or {})
                   .get("track_alignment") or {}).get("assignments") or []
    for row_index, path in slot_pending.items():
        assignment = next((a for a in assignments
                           if isinstance(a, dict) and int(a.get("local_index", -1)) == row_index), None)
        if not assignment or assignment.get("status") != "matched" or not assignment.get("deterministic_metadata_slot"):
            return _refuse_file("file_unverified", path, [], float(file_durations.get(_s(path)) or 0.0),
                                "AcoustID has no match for this file and its title, position and length "
                                "are not independently corroborated")
        try:
            target = mb_tracks[int(assignment.get("target_index"))]
        except (TypeError, ValueError, IndexError):
            return _fail("file_unverified")
        tid = _s(target.get("mb_trackid")).strip().lower()
        if not (("mbid", tid) in wanted_keys
                or ("pos", int(target.get("disc") or 1), int(target.get("track") or 0)) in wanted_keys):
            return _fail("track_not_requested")
        if tid in used:
            return _fail("duplicate_track")
        used.add(tid)
        out["files"].append({"path": path, "recording_id": tid,
                             "disc": int(target.get("disc") or 1), "track": int(target.get("track") or 0)})

    if not decision.get("action_allowed"):
        return _fail("identity_conflict")
    out["ok"] = True
    return out


def _repair_album_mbid_sticking_once(album_id: int, mb_albumid: str,
                                     log: Optional[List[str]] = None, *,
                                     repair_tracks: bool = True,
                                     write_tags: bool = False,
                                     cancel_event=None) -> Dict[str, Any]:
    """Repair MB release/recording IDs for one already-validated album."""
    try:
        aid = int(album_id or 0)
    except Exception:
        aid = 0
    mbid = _s(mb_albumid).strip().lower()
    summary = {
        "album_id": aid,
        "changed": False,
        "release_item_rows": 0,
        "track_rows": 0,
        "write_returncode": None,
    }
    if aid <= 0 or not _MB_UUID_RE.match(mbid):
        return summary

    album_changed = False
    if repair_tracks:
        try:
            plan_res = composite_workflows.plan_album_mb_track_repair({"album_id": aid, "mb_albumid": mbid})
            if plan_res.get("ok"):
                op_id = plan_res.get("operation_id")
                updated_count = int(plan_res.get("updated") or 0)
                # SEC-002 Wave 19 final review: a Plan with zero recording-ID
                # repairs can still have pending release-only stamping (the
                # engine no longer returns a "release_rows_updated" field on
                # Plan at all -- that check always silently discarded a real,
                # unapplied transaction). Apply whenever the engine says
                # there is anything to do, not just when updated_count > 0.
                needs_apply = bool(op_id) and (
                    updated_count > 0
                    or bool(plan_res.get("release_stamping_needed"))
                    or int(plan_res.get("release_stamp_rows") or 0) > 0
                )
                if needs_apply:
                    apply_res = composite_workflows.apply_album_mb_track_repair(op_id, write_tags=write_tags)
                    if apply_res.get("ok"):
                        summary["track_rows"] = updated_count
                        summary["release_item_rows"] = int(apply_res.get("release_stamp_rows") or 0)
                        album_changed = True
                        if log is not None:
                            log.append(
                                f"  [mbid] Auto-repaired {updated_count} recording ID(s), "
                                f"stamped release ID on {summary['release_item_rows']} row(s) for album_id {aid}."
                            )
        except Exception as ex:
            if log is not None:
                log.append(f"  [mbid] WARN auto recording-ID repair skipped for album_id {aid}: {ex}")

    summary["changed"] = bool(album_changed)
    return summary


# ── Discography / Wanted ──────────────────────────────────────────────────────

def _normalize_album(s: str) -> str:
    """Normalise album title for fuzzy disk-vs-discography comparison."""
    s = _restore_time_colon_title(s or "").lower()
    s = s.replace("&", " and ")
    # Strip common edition suffixes
    s = re.sub(r'\s*[\(\[](deluxe|remaster(?:ed)?|expanded|anniversary|super|special|bonus|explicit|clean|edition|version|mono|stereo)[^\)\]]*[\)\]]', '', s, flags=re.I)
    s = re.sub(r'\s*-\s*(deluxe|remaster(?:ed)?|expanded|anniversary|super|special|bonus|explicit|clean|mono|stereo)\s*(edition|version)?\s*$', '', s, flags=re.I)
    s = re.sub(r'\s*\(\d{4}\)\s*$', '', s)       # strip trailing year
    s = re.sub(r'[^\w\s]', ' ', s)               # punct → space
    s = re.sub(r'\s+', ' ', s).strip()
    return s


def _album_key(s: str) -> str:
    """Compact album key used for fuzzy cross-source title matching."""
    key = re.sub(r'[^a-z0-9]', '', _normalize_album(s))
    if key:
        return key
    # Punctuation-only album titles like "+", "=", "÷", and "-" are real
    # releases. Preserve a symbol key so discography/Lidarr matching does not
    # collapse them all into an empty string.
    raw = (s or "").lower().replace("&", " and ")
    raw = re.sub(r'\s*[\(\[]\d{4,8}[\)\]]\s*$', '', raw).strip()
    raw = re.sub(r'\s+', '', raw)
    return ("sym_" + urllib.parse.quote(raw, safe="")) if raw else ""


def _album_title_match(title: str, index: Dict[str, set], *, rgid: str = "") -> tuple:
    """Return (matched, reason) for a remote release title against local albums."""
    if rgid and rgid.lower() in index.get("rgids", set()):
        return True, "release-group-id"
    norm = _normalize_album(title)
    key = _album_key(title)
    if norm and norm in index.get("norms", set()):
        return True, "title"
    if key and key in index.get("keys", set()):
        return True, "title"
    if key:
        for other in index.get("keys", set()):
            if len(key) >= 8 and len(other) >= 8 and (key in other or other in key):
                return True, "fuzzy-title"
            if len(key) >= 8 and len(other) >= 8 and difflib.SequenceMatcher(None, key, other).ratio() >= 0.92:
                return True, "fuzzy-title"
    return False, ""


def _disc_number_from_path(path: str) -> int:
    try:
        parts = Path(_s(path).replace("\\", "/")).parts[:-1]
    except Exception:
        return 0
    for part in reversed(parts):
        match = re.search(
            r"(?i)(?:^|[^a-z0-9])(?:cd|disc|disk)\s*0*(\d{1,2})(?:[^a-z0-9]|$)",
            _s(part),
        )
        if match:
            try:
                return int(match.group(1))
            except Exception:
                return 0
    return 0


def _parse_leading_int(value: Any) -> int:
    """First run of digits in ``value`` (handles embedded ``"5/12"`` / ``"5"``)."""
    m = re.match(r"\s*(\d+)", _s(value))
    return int(m.group(1)) if m else 0


def _independent_slot_position(original_name: str, embedded: Dict[str, Any]) -> Tuple[int, int, bool]:
    """Disc/track from evidence INDEPENDENT of the circular staged filename
    (F1-POSITION): the embedded disc/track tags and the ORIGINAL pre-rename
    download basename. The staged name was set by the system to the target slot,
    so a position read off it is trivially true and proves nothing.

    Returns ``(disc, track, corroborated)``; ``corroborated`` is False when
    NEITHER independent source carries a track number -- position then cannot be
    corroborated and the NO_RESULT slot must fail closed to review (Option C)."""
    emb_track = _parse_leading_int(embedded.get("track"))
    emb_disc = _parse_leading_int(embedded.get("disc"))
    nums = _slskd_track_numbers_from_name(original_name) if _s(original_name).strip() else []
    name_disc, name_track = (nums[0] if nums else (0, 0))
    track = emb_track or name_track
    disc = emb_disc or name_disc
    return (max(disc or 1, 1), max(track, 0), track > 0)


def _audio_position_from_path(path: str) -> tuple:
    nums = _slskd_track_numbers_from_name(Path(_s(path).replace("\\", "/")).name)
    disc, track = (nums[0] if nums else (0, 0))
    path_disc = _disc_number_from_path(path)
    if path_disc and (not disc or disc == 1):
        disc = path_disc
    return max(int(disc or 1), 1), max(int(track or 0), 0)


def _is_configured_root(path: Path) -> bool:
    """True when ``path`` is the music library, the downloads mount, a staging
    root or a configured download mount (playlist, torrent, qBittorrent)."""
    from backend.app_runtime import PLAYLIST_DOWNLOAD_ROOT, QBIT_REPAIR_ALLOWED_ROOTS, TORRENT_SOURCE_ROOTS
    roots = (MUSIC_ROOT, DOWNLOADS_ROOT, PLAYLIST_DOWNLOAD_ROOT, *TORRENT_SOURCE_ROOTS,
             *QBIT_REPAIR_ALLOWED_ROOTS, *composite_workflows._get_staging_roots())
    here = os.path.realpath(str(path))
    return any(here == os.path.realpath(str(root)) for root in roots)


def _load_recovery_carrier_for_folder(folder_path: str) -> Optional[Dict[str, Any]]:
    """The recovery carrier bound to this exact staged folder, or None.

    Identity comes from the carrier store (written at download time), never
    parsed from the folder name (ADR-0002). Best-effort: a store/lookup
    failure simply means "no carrier" and the normal preflight runs."""
    if not _s(folder_path).strip():
        return None
    try:
        from backend import recovery_carrier
        carrier = recovery_carrier.load_for_folder(folder_path)
    except Exception:
        return None
    # A carrier is only usable as recovery identity with a canonical Release
    # Group (ADR-0002); without it this is not a recovery.
    if carrier and _s(carrier.get("mb_releasegroupid")).strip():
        return carrier
    return None


def _carrier_expected_as_wanted(carrier: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The carrier's expected (missing) tracks in the shape the deterministic
    per-recording proof consumes. ``recording_id`` maps to ``mb_trackid``
    because ``_fetch_mb_release_tracklist`` stores the MB recording id there;
    ``_wanted_track_key`` keys on it (or on disc/track position)."""
    out: List[Dict[str, Any]] = []
    source = carrier.get("expected_tracks") or carrier.get("wanted_tracks") or []
    for t in source:
        if not isinstance(t, dict):
            continue
        out.append({
            "mb_trackid": _s(t.get("recording_id") or t.get("mb_trackid") or t.get("mb_recordingid")).strip().lower(),
            "track": t.get("track") or t.get("track_no") or t.get("position"),
            "disc": t.get("disc") or t.get("disc_no") or t.get("medium"),
            "title": _s(t.get("title")),
        })
    return out


def _recovery_duration_tolerance_ok(expected_duration_ms: Any,
                                    measured_length_seconds: Any) -> bool:
    """Supplemental duration agreement for a proven single-track-recovery file.

    The carrier/MB expected duration is MILLISECONDS (``expected_tracks[].
    duration``, sourced from MB ``duration_ms``); the measured audio length is
    SECONDS. They are CONVERTED before comparison -- never compared raw -- and
    judged with the canonical duration tolerance (backend.matching). Unknown
    (<=0) on either side yields no opinion (True): duration is tier-4
    supplemental evidence and must never override the AcoustID recording proof
    or manufacture a mismatch from missing data (ADR-0003)."""
    from backend.matching.recording import DURATION_TOLERANCE_SECONDS
    try:
        expected_s = float(expected_duration_ms or 0) / 1000.0
        measured_s = float(measured_length_seconds or 0)
    except (TypeError, ValueError):
        return True
    if expected_s <= 0 or measured_s <= 0:
        return True
    return abs(expected_s - measured_s) <= max(float(DURATION_TOLERANCE_SECONDS), expected_s * 0.05)


def _recovery_duration_conflicts(proof_files: List[Dict[str, Any]],
                                 proof_file_hits: List[Tuple[str, Optional[List[Dict[str, Any]]]]],
                                 candidates: List[Dict[str, Any]],
                                 carrier: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Duration mismatches among the AcoustID-proven recovery files.

    Expected per-recording duration comes from the carrier's ``expected_tracks``
    (MILLISECONDS). The measured length (SECONDS) comes from an independently
    trustworthy source only -- the matched AcoustID hit's duration, else the
    engine-reported file length -- never a local media-tag read (SEC-002
    engine ownership). A file with no measured length is skipped (no opinion).
    """
    expected_ms: Dict[str, Any] = {}
    for t in carrier.get("expected_tracks") or []:
        if not isinstance(t, dict):
            continue
        rid = _s(t.get("recording_id") or t.get("mb_trackid") or t.get("mb_recordingid")).strip().lower()
        dur = t.get("duration") if t.get("duration") is not None else t.get("duration_ms")
        if rid and dur:
            expected_ms[rid] = dur
    hits_by_path = {_s(p): (h or []) for p, h in proof_file_hits}
    length_by_path = {_s(c.get("path")): c.get("length") for c in candidates if float(c.get("length") or 0) > 0}
    conflicts: List[Dict[str, Any]] = []
    for f in proof_files:
        rid = _s(f.get("recording_id")).strip().lower()
        exp = expected_ms.get(rid)
        if not exp:
            continue
        path = _s(f.get("path"))
        measured = None
        for hit in hits_by_path.get(path, []):
            if _s(hit.get("mb_trackid")).strip().lower() == rid and hit.get("duration"):
                measured = hit.get("duration")
                break
        if measured is None:
            measured = length_by_path.get(path)
        if measured is None or float(measured or 0) <= 0:
            continue
        if not _recovery_duration_tolerance_ok(exp, measured):
            conflicts.append({"path": path, "recording_id": rid,
                              "expected_duration_ms": exp, "measured_length_seconds": measured})
    return conflicts


# Carrier states a best-effort preflight evidence write must never clobber: a
# claimed ('importing') or completed/terminal carrier is owned by its recovery
# job, not by a late folder re-scan.
_CARRIER_PREFLIGHT_NO_DOWNGRADE = frozenset(
    {"importing", "imported", "rolled_back", "failed"})


def _record_carrier_preflight_evidence(carrier: Dict[str, Any],
                                       result: Dict[str, Any]) -> None:
    """Record what this single-track-recovery preflight proved into the carrier
    (HOOK contract). Verified -> state 'verifying' (+VERIFIED checkpoint);
    anything uncertain keeps the file staged for review -> 'review_required'.
    Evidence only records what was proven; it never lowers a threshold. Purely
    best-effort: a carrier write race/failure must never change the preflight
    outcome. Only fires when audio files were actually evaluated."""
    if int(result.get("audio_count") or 0) <= 0:
        return
    carrier_id = _s(carrier.get("carrier_id"))
    if not carrier_id:
        return
    proof = result.get("missing_track_proof") or {}
    decision = result.get("matching_decision") or {}
    verified = bool(result.get("ok") and proof.get("ok"))
    evidence = {
        "stage": "folder_release_preflight",
        "verified": verified,
        "matches": int(result.get("matches") or 0),
        "expected": int(result.get("expected") or 0),
        "audio_count": int(result.get("audio_count") or 0),
        "release_group_id": _s(result.get("release_group_id") or decision.get("release_group_id")),
        "proof_reason_code": _s(proof.get("reason_code")),
        "proof_files": list(proof.get("files") or []),
        "acoustid_mismatch": bool(result.get("acoustid_mismatch")),
        "rejection_reason": "" if verified else _preflight_rejection_reason(result),
    }
    try:
        from backend import recovery_carrier
        current = recovery_carrier.get_carrier(carrier_id)
        if not current:
            return
        # No-downgrade guard: a delayed/concurrent preflight on the same staged
        # folder must never move a carrier that has already been CLAIMED for
        # import or reached a terminal state back to 'verifying'/'review_required'
        # -- doing so would reopen the _recovery_claim_importing state gate for a
        # second claimer (duplicate import). CAS on the just-read revision also
        # closes the read->write window if a claim lands concurrently.
        if _s(current.get("state")) in _CARRIER_PREFLIGHT_NO_DOWNGRADE:
            return
        recovery_carrier.advance_state(
            carrier_id,
            "verifying" if verified else "review_required",
            checkpoint="VERIFIED" if verified else "",
            evidence=evidence,
            expected_revision=int(current.get("revision") or 0),
        )
    except Exception:
        # Best-effort only (ADR-0003 safety): never fail the preflight on a
        # carrier write (including a lost CAS against a concurrent claim).
        pass


def _folder_release_preflight(folder_path: str, mb_albumid: str,
                              existing_album_id: int = 0,
                              log: Optional[list] = None, *,
                              fingerprint_evidence: bool = False,
                              wanted_tracks: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Check a folder/current album against an MB release before destructive repair.

    `wanted_tracks` (missing-track fill of `existing_album_id`): when the
    normal identity decision refuses, try `_missing_track_recording_proof`
    on the folder's files; its result is kept as `missing_track_proof`.

    `fingerprint_evidence` (I-8, opt-in): give each locally scanned file's
    answered AcoustID hits to the canonical evaluator. Only the deterministic
    folder identification sets it; every other caller keeps the earlier
    behavior, so fingerprints do not widen AI or repair gates.

    HOOK(music-identity): a single-track recovery must not be judged against
    the full release tracklist. When a recovery carrier exists for this folder
    (backend.recovery_carrier.load_for_folder), make this a first-class
    single-track-recovery preflight mode keyed off the carrier's existing
    album + canonical RG + expected tracks, rather than relying on the
    `existing_album_id`-only subset relaxation below (the Phase-1 gap). Do NOT
    lower the AcoustID/confidence/identity-proof thresholds."""
    result: Dict[str, Any] = {
        "ok": False,
        "matches": 0,
        "expected": 0,
        "audio_count": 0,
        "examples": [],
        "release_title": "",
        "release_artist": "",
        "release_group": "",
        "folder_artist": "",
        "artist_score": 0.0,
        "artist_ok": True,
        "acoustid_release_hits": {},
        "acoustid_target_hits": 0,
        "acoustid_top_release": "",
        "acoustid_top_hits": 0,
        "acoustid_mismatch": False,
        "error": "",
        # Distinguishes "we could not even determine confidence because the
        # scan/inspection itself failed" (an infrastructure/connectivity
        # problem -- retryable) from every other preflight failure below
        # (genuine evidence gaps: low track-match ratio, artist conflict,
        # no MusicBrainz match -- correctly needs human review, not a
        # retry). Found live (Wave 26 Docker acceptance round, engine-
        # offline scenario): both cases previously landed in the same
        # terminal "review_created" status, permanently stranding a
        # transient engine-connectivity failure with no automated retry
        # path at all.
        "scan_unavailable": False,
    }

    # HOOK(music-identity): first-class single-track-recovery preflight mode.
    # When a durable recovery carrier is bound to this exact staged folder, the
    # canonical identity (existing album + canonical Release Group + the
    # expected missing track(s)) comes from the carrier store -- never
    # re-derived from the folder name (ADR-0002, Phase-1 root cause). This
    # routes verification through the deterministic per-recording proof
    # (_missing_track_recording_proof) keyed off the carrier, rather than the
    # existing_album_id-only tracklist-ratio relaxation below. Thresholds are
    # NOT lowered (ADR-0003): a single-track download is verified against the
    # intended existing album, and simply not rejected for lacking all album
    # tracks.
    recovery_carrier_rec = _load_recovery_carrier_for_folder(folder_path)
    if recovery_carrier_rec:
        existing_album_id = int(recovery_carrier_rec.get("existing_album_id") or existing_album_id or 0)
        carrier_release = _s(recovery_carrier_rec.get("release_id")).strip().lower()
        if _is_valid_mb_uuid(carrier_release):
            # Verify against the existing album's own release (edition the
            # expected tracks were derived from); the canonical RG stays the
            # album identity and is re-checked by the matching decision.
            mb_albumid = carrier_release
        if not wanted_tracks:
            wanted_tracks = _carrier_expected_as_wanted(recovery_carrier_rec)
        # Give the canonical evaluator each file's AcoustID evidence; the
        # proof below requires it and never widens any other gate.
        fingerprint_evidence = True
        result["recovery_mode"] = True
        result["recovery_carrier_id"] = _s(recovery_carrier_rec.get("carrier_id"))

    mb = _fetch_mb_release_tracklist(mb_albumid, log)
    if not mb.get("ok"):
        result["error"] = mb.get("error") or "MusicBrainz release lookup failed"
        return result
    mb_tracks = mb.get("tracks") or []
    result["expected"] = len(mb_tracks)
    result["release_title"] = mb.get("release_title", "")
    result["release_artist"] = mb.get("release_artist", "")
    result["release_group"] = mb.get("release_group", "")
    if not mb_tracks:
        result["error"] = "MusicBrainz release has no tracks"
        return result

    source = Path(folder_path)
    # Only the Beets library has a known Artist/Album layout. Outside it the
    # parent ("batch", "FLAC", a slskd user folder) is a container, not an
    # artist, and a configured root's own name never is one either (#299 F1):
    # neither is artist evidence.
    folder_artist = _artist_folder_name_without_mbid(source.parent.name) if (
        _path_is_under(source, MUSIC_ROOT) and not _is_configured_root(source.parent)
    ) else ""
    result["folder_artist"] = folder_artist
    try:
        folder_key = _canonical_normalize_artist(folder_artist)
        release_key = _canonical_normalize_artist(result["release_artist"])
        if folder_key and release_key:
            folder_tokens = set(folder_key.split())
            release_tokens = set(release_key.split())
            score = _canonical_similarity(folder_key, release_key)
            result["artist_score"] = round(score, 3)
            result["artist_ok"] = bool(folder_tokens & release_tokens) or score >= 0.48
    except Exception:
        result["artist_ok"] = True

    audio_files: List[Path] = []
    inspect_evidence: Optional[Dict[str, Any]] = None
    try:
        # SEC-002 CodeQL repository-wide closure finding (alerts #6093/#6095):
        # this walk had no containment check at all, unlike the sibling
        # _folder_import_track_count() (fixed in Wave 1, SEC-002 main
        # backlog #334/#335) which checks the exact same pattern.
        #
        # Scoped to just this local-enumeration block (not the whole
        # function, and not aborting the preflight) -- a folder outside
        # MUSIC_ROOT/DOWNLOADS_ROOT is a normal, expected case here, not
        # necessarily an attack: this container frequently has no local
        # media mount at all (see composite_workflows.inspect_import_source's own
        # docstring), and the code a few lines below already has a real
        # fallback for exactly that case -- when the local scan finds
        # nothing, it asks the *engine* to inspect the source instead
        # (composite_workflows.inspect_import_source), which independently
        # re-validates folder_path against its own resolve_safe_path()
        # allowed-root policy on the engine side (backend/beets_control_agent.py
        # inspect_import_source()) regardless of what this function passes
        # it. Gating the local shortcut here does not weaken security --
        # it removes an unauthenticated local-disk side channel that
        # bypassed the engine's own authoritative check entirely, and lets
        # every caller safely fall through to that already-validated path.
        if (
            (_path_is_under(source, MUSIC_ROOT) or _path_is_under(source, DOWNLOADS_ROOT))
            and source.is_dir()
        ):
            audio_files = sorted(
                [p for p in source.rglob("*")
                 if p.is_file() and p.suffix.lower() in AUDIO_EXT],
                key=lambda p: str(p).lower(),
            )
    except Exception as ex:
        _app_logger.warning("Could not scan source folder locally: %s", type(ex).__name__)

    scan_exception_reason = ""
    if not audio_files and folder_path:
        try:
            inspect_res = composite_workflows.inspect_import_source(folder_path, "reimport")
            if inspect_res.get("ok"):
                inspect_evidence = inspect_res
            else:
                scan_exception_reason = _s(inspect_res.get("error") or "").strip()
        except Exception as scan_ex:
            # Previously a bare `except: pass` -- silently discarded the
            # real reason (engine offline, auth failure, timeout, path
            # rejection) and reported the same generic message for all of
            # them. Preserved now so scan_unavailable's caller can log a
            # truthful, specific reason instead of just "Could not scan".
            scan_exception_reason = str(scan_ex)

    if not audio_files and not inspect_evidence:
        result["error"] = (
            f"Could not scan source folder: {scan_exception_reason}" if scan_exception_reason
            else "Could not scan source folder."
        )
        result["scan_unavailable"] = True
        return result

    result["audio_count"] = len(inspect_evidence.get("audio_files") or []) if inspect_evidence else len(audio_files)

    acoustid_release_hits: Dict[str, int] = {}
    try:
        if audio_files:
            acoustid_release_hits = _acoustid_multi_file([str(p) for p in audio_files])
    except Exception as ex:
        if log is not None:
            log.append(f"  [preflight] AcoustID warning: {ex}")
    if acoustid_release_hits:
        filling = bool(result.get("recovery_mode")) or bool(
            existing_album_id and len(audio_files) < int(result.get("expected") or 0))
        target_mbid = _s(mb_albumid).strip().lower()
        target_hits = sum(
            int(hits or 0)
            for rid, hits in acoustid_release_hits.items()
            if _s(rid).strip().lower() == target_mbid
        )
        top_release, top_hits = max(
            acoustid_release_hits.items(),
            key=lambda item: int(item[1] or 0),
        )
        result.update({
            "acoustid_release_hits": acoustid_release_hits,
            "acoustid_target_hits": int(target_hits or 0),
            "acoustid_top_release": top_release,
            "acoustid_top_hits": int(top_hits or 0),
            # Release membership says which album a folder is, not which
            # track a file is (MI-7): a fill of an existing album, or a
            # single-track recovery, is judged by its recording-level proof,
            # so the release-level mismatch applies to whole folders only.
            "acoustid_mismatch": bool(
                not filling
                and target_mbid
                and top_release
                and _s(top_release).strip().lower() != target_mbid
                and int(target_hits or 0) == 0
            ),
        })

    candidates: List[Dict[str, Any]] = []
    seen_keys: set = set()

    def _add_candidate(title: str, path: str = "", track: int = 0,
                       disc: int = 1, mb_trackid: str = "",
                       length: float = 0.0,
                       acoustid_hits: Optional[List[Dict[str, Any]]] = None,
                       embedded_release_group_id: str = "",
                       embedded_artist_id: str = "",
                       original_name: str = "",
                       embedded_title: str = "") -> None:
        key = (_album_track_norm(title), _s(path), int(track or 0), int(disc or 1))
        if key in seen_keys:
            return
        seen_keys.add(key)
        row = {
            "title": _s(title) or Path(_s(path)).stem,
            "path": _s(path),
            "track": int(track or 0),
            "disc": int(disc or 1),
            "mb_trackid": _s(mb_trackid).strip().lower(),
            "length": float(length or 0),
        }
        # I-8: per-file fingerprint evidence for the canonical evaluator. The
        # key is set only for a real AcoustID answer ([] = no result); a
        # lookup that was never answered stays absent, which the evaluator
        # reads as UNAVAILABLE, never as negative evidence.
        if acoustid_hits is not None:
            row["acoustid_hits"] = acoustid_hits
        # F5/C2 (ARCH-030): thread engine/tag-supplied embedded Release-Group
        # and artist identity through so the F7 contradiction guard in
        # backend.matching.evidence (which reads embedded_release_group_id /
        # embedded_artist_id on each local track) is EFFECTIVE on the preflight
        # slot path -- a mistagged file self-identifying as a different RG/
        # artist must fail closed to review, never silently fill a slot. Absent
        # embedded identity (the common fresh-download case) stays absent: it is
        # neutral, never a positive, so it cannot by itself unlock auto-accept.
        if _s(embedded_release_group_id).strip():
            row["embedded_release_group_id"] = _s(embedded_release_group_id).strip().lower()
        if _s(embedded_artist_id).strip():
            row["embedded_artist_id"] = _s(embedded_artist_id).strip().lower()
        # Option C: the ORIGINAL pre-rename download name and the EMBEDDED title
        # tag, the two independent title corroborators for the slot gate. Absent
        # => the slot cannot fire (fail closed), never laundered from the staged
        # (renamed-to-target) filename.
        if _s(original_name).strip():
            row["original_name"] = _s(original_name).strip()
        if _s(embedded_title).strip():
            row["embedded_title"] = _s(embedded_title).strip()
        candidates.append(row)

    unfingerprintable: set = set()  # files fpcalc could not fingerprint (not an AcoustID failure)
    # fpcalc-measured duration (SECONDS) per staged file, surfaced by the
    # AcoustID answer. The only measured duration a genuine NO_RESULT file can
    # offer the deterministic-metadata-slot tier (ADR-0007); fingerprint-
    # derived, never a local media-tag read.
    file_measured_durations: Dict[str, float] = {}

    def _file_acoustid_hits(path: Path) -> Optional[List[Dict[str, Any]]]:
        unfingerprintable.discard(str(path))  # only the latest outcome for a path counts
        file_measured_durations.pop(str(path), None)
        try:
            outcome = _acoustid_lookup_cached_outcome(str(path))
        except Exception as ex:
            if log is not None:
                log.append(f"  [preflight] AcoustID lookup warning: {type(ex).__name__}")
            return None
        if outcome.answered:
            try:
                measured = float((outcome.evidence or {}).get("duration") or 0.0)
            except (TypeError, ValueError):
                measured = 0.0
            if measured > 0:
                file_measured_durations[str(path)] = measured
            return list(outcome.data or [])
        if (outcome.evidence or {}).get("fingerprintable") is False:
            unfingerprintable.add(str(path))
        return None

    if inspect_evidence:
        for entry in inspect_evidence.get("audio_files") or []:
            rel_path = _s(entry.get("relative_path"))
            props = entry.get("properties") if isinstance(entry.get("properties"), dict) else {}
            disc = int(props.get("disc") or 1)
            track = int(props.get("track") or 0)
            if not track or not disc:
                path_disc, path_track = _audio_position_from_path(rel_path)
                if not track:
                    track = path_track
                if not disc or disc == 1:
                    disc = path_disc or 1
            title = _s(props.get("title")) or _slskd_title_guess_from_name(Path(rel_path).name) or Path(rel_path).stem
            mb_trackid = _s(props.get("mb_trackid"))
            length = float(props.get("length") or 0.0)
            # D2: thread real per-file AcoustID hits into the album-decision
            # alignment so an answered-empty lookup is seen as NO_RESULT, not
            # the fingerprint-blind UNAVAILABLE default (track_alignment.py).
            # In the no-local-mount topology we cannot fpcalc here, so hits can
            # only come pre-attached (engine inspection or, later, the recovery
            # carrier); absent that they correctly stay UNAVAILABLE. A present
            # key -- including [] for a genuine no_result -- is threaded as-is.
            inspect_hits = entry.get("acoustid_hits")
            if inspect_hits is None:
                inspect_hits = props.get("acoustid_hits")
            # F5/C2: engine inspection reads the staged file's own embedded MB
            # tags. Thread any embedded Release-Group / artist identity so a
            # mistagged file that contradicts the target is caught by the F7
            # guard (backend.matching.evidence) instead of silently slotting.
            embedded_rg = _s(entry.get("embedded_release_group_id")
                             or props.get("mb_releasegroupid")
                             or props.get("embedded_release_group_id"))
            embedded_artist = _s(entry.get("embedded_artist_id")
                                 or props.get("mb_albumartistid")
                                 or props.get("mb_artistid")
                                 or props.get("embedded_artist_id"))
            # Option C corroborators from engine inspection: the embedded title
            # tag (props.title is the file's own tag, authoritative, not the
            # staged name) and the ORIGINAL pre-rename download name when the
            # inspection/carrier supplied it. Absent original name => the slot
            # fails closed (manual review), never laundered from the staged name.
            original_name = _s(entry.get("original_name") or props.get("original_name"))
            embedded_title = _s(props.get("title"))
            _add_candidate(
                title, rel_path, track=track, disc=disc, mb_trackid=mb_trackid, length=length,
                acoustid_hits=inspect_hits if (fingerprint_evidence and inspect_hits is not None) else None,
                embedded_release_group_id=embedded_rg,
                embedded_artist_id=embedded_artist,
                original_name=original_name,
                embedded_title=embedded_title,
            )
    else:
        # Q1b-D14: the files' own embedded MusicBrainz tags are tier-1 identity
        # evidence (embedded Recording ID, Release Group and album-artist MBID,
        # title and position). Embedded Beets reads the mounted folder locally
        # (ADR 0006), so they are threaded into the canonical evaluator here,
        # exactly as the engine-inspection branch above threads them. Without
        # this a fully tagged album scored "0 of N tracks verified" and never
        # reached Stage 2b. A contradicting embedded Release Group or artist is
        # still a conflict (F7, backend.matching.evidence), and an untagged file
        # keeps the filename-only row it had before.
        local_embedded = embedded_identity_map_for_folder(folder_path)
        for fpath in audio_files:
            disc, track = _audio_position_from_path(str(fpath))
            emb = local_embedded.get(str(fpath)) or {}
            tag_track, tag_disc = _parse_leading_int(emb.get("track")), _parse_leading_int(emb.get("disc"))
            # Fingerprint first so the fpcalc-measured duration is recorded
            # before the candidate row is built (slot evidence, ADR-0007).
            hits = _file_acoustid_hits(fpath) if fingerprint_evidence else None
            _add_candidate(
                _s(emb.get("title")) or _slskd_title_guess_from_name(fpath.name) or fpath.stem,
                str(fpath),
                track=tag_track or track,
                disc=tag_disc or disc or 1,
                mb_trackid=_s(emb.get("mb_recording_id")),
                length=file_measured_durations.get(str(fpath), 0.0),
                acoustid_hits=hits,
                embedded_release_group_id=_s(emb.get("mb_releasegroupid")),
                # Album artist only: a track artist MBID names the featured
                # artist on a "feat." track and would read as a false conflict.
                embedded_artist_id=_s(emb.get("mb_albumartistid")),
                embedded_title=_s(emb.get("title")),
            )

    existing_recordings: set = set()
    if existing_album_id:
        try:
            rows = composite_workflows.find_all_items_by_album_id(int(existing_album_id))
            sorted_rows = sorted(
                rows,
                key=lambda r: (
                    int(r.get("disc") or 1),
                    int(r.get("track") or 0),
                    _s(r.get("title") or ""),
                    int(r.get("id") or 0),
                ),
            )
            for row in sorted_rows:
                if _s(row.get("mb_trackid")).strip():
                    existing_recordings.add(_s(row.get("mb_trackid")).strip().lower())
                _add_candidate(
                    _s(row.get("title")),
                    _s(row.get("path")),
                    track=int(row.get("track") or 0),
                    disc=int(row.get("disc") or 1),
                    mb_trackid=_s(row.get("mb_trackid")),
                    length=float(row.get("length") or 0),
                )
        except BeetsUnavailableError as ex:
            result["scan_unavailable"] = True
            result["error"] = f"Beets engine unavailable: {ex}"
            if log is not None:
                log.append(f"  [preflight] Engine unavailable reading existing album {existing_album_id}: {ex}")
            return result
        except Exception as ex:
            if log is not None:
                log.append(f"  [preflight] Existing item read warning: {ex}")

    matched_indices: set = set()
    # PD-08: the folder's own files, apart from an existing album's library
    # items (also candidates above). "Folder match" divides by the folder's
    # audio count, so it must count only matches made by those files -- else
    # one folder file next to a 12-track album read "Folder match 1200%" and
    # the small-folder gate below could pass on the album's matches.
    folder_paths = {str(p) for p in audio_files}
    if inspect_evidence:  # F6: engine-inspected folder files carry their relative path
        folder_paths |= {_s(e.get("relative_path")) for e in inspect_evidence.get("audio_files") or []}
        folder_paths.discard("")
    folder_matched_indices: set = set()
    best_lines: List[str] = []
    for item in candidates:
        best = _best_album_track_match(item, mb_tracks)
        idx = int(best.get("idx", -1))
        score = float(best.get("score") or 0.0)
        title_score = float(best.get("title_score") or 0.0)
        if idx >= 0 and (
            (best.get("exact_mbid") and title_score >= _MB_TRACK_REPAIR_MATCH_THRESHOLD)
            or (not best.get("exact_mbid") and score >= _MB_TRACK_PREFLIGHT_MATCH_THRESHOLD)
        ):
            matched_indices.add(idx)
            if _s(item.get("path")) in folder_paths:
                folder_matched_indices.add(idx)
        if len(best_lines) < 5:
            mbt = best.get("track") or {}
            best_lines.append(
                f"    {item.get('title','')!r} -> {mbt.get('title','?')!r} ({score:.0%})"
            )

    matches = len(matched_indices)
    expected = len(mb_tracks)
    min_required = max(1, min(expected, int(expected * 0.60)))
    # Do not demand 60% when importing a small missing subset into an existing album.
    if existing_album_id and audio_files and len(audio_files) < expected:
        min_required = max(1, min(len(audio_files), int(len(audio_files) * 0.60)))
    max_audio_allowed = expected + max(1, expected // 4)
    too_many_extras = (
        bool(audio_files)
        and len(audio_files) > max_audio_allowed
        and matches < max(1, int(len(audio_files) * 0.80))
    )
    if too_many_extras:
        result["error"] = (
            f"Folder has {len(audio_files)} audio file(s) but release has "
            f"{expected} track(s)"
        )
    match_ratio = matches / max(1, expected)
    source_match_ratio = len(folder_matched_indices) / max(1, result["audio_count"])
    source_match_ratio = min(1.0, source_match_ratio)
    # High track-match confidence overrides a failed artist check (handles artist renames, e.g. Kanye → Ye)
    artist_gate = bool(result.get("artist_ok", True)) or match_ratio >= 0.80
    oversized_subset = _preflight_oversized_subset_complete({
        **result,
        "matches": matches,
        "expected": expected,
        "audio_count": len(audio_files),
    })
    gate_ok = _preflight_tracklist_gate_ok(
        matches,
        min_required,
        artist_gate,
        too_many_extras,
        oversized_subset,
    )
    if (
        not gate_ok
        and not too_many_extras
        and audio_files
        and len(audio_files) <= 3
        and matches >= 1
        and source_match_ratio >= 1.0
    ):
        gate_ok = True
    local_album_title = ""
    local_artist_name = result.get("folder_artist") or ""
    local_rgid = ""

    # Local evidence for the album-matching decision: an existing album comes
    # from Beets (composite_workflows), never a direct Beets DB read. Folder
    # files' embedded tags are read from the mounted folder (ADR 0006, Q1b-D14);
    # anything unresolved stays unresolved and the decision falls through to
    # review_required.
    album_row = None
    if existing_album_id:
        try:
            album_row = composite_workflows.get_album(existing_album_id)
        except Exception:
            album_row = None
        if album_row:
            local_album_title = _s(album_row.get("album"))
            if _s(album_row.get("albumartist")):
                local_artist_name = _s(album_row.get("albumartist"))
            if _s(album_row.get("mb_releasegroupid")):
                local_rgid = _s(album_row.get("mb_releasegroupid"))

    if not local_album_title and inspect_evidence:
        for entry in inspect_evidence.get("audio_files") or []:
            props = entry.get("properties") if isinstance(entry.get("properties"), dict) else {}
            if _s(props.get("album")):
                local_album_title = _s(props.get("album"))
            if _s(props.get("mb_releasegroupid")):
                local_rgid = _s(props.get("mb_releasegroupid"))
            if local_album_title and local_rgid:
                break

    if not local_rgid and not inspect_evidence:
        # Q1b-D14: a Release Group every tagged folder file agrees on is the
        # folder's own tier-1 album identity (two different ones stay unset;
        # the per-file F7 check then flags the files that disagree).
        tagged = {_s(c.get("embedded_release_group_id")) for c in candidates
                  if _s(c.get("path")) in folder_paths and _s(c.get("embedded_release_group_id"))}
        if len(tagged) == 1:
            local_rgid = next(iter(tagged))

    if not local_album_title and folder_path:
        local_album_title = Path(folder_path).name

    matching_decision = build_album_matching_decision(
        current={
            "album": local_album_title,
            "artist": local_artist_name,
            "mb_releasegroupid": local_rgid,
        },
        candidate={
            "mb_releasegroupid": result.get("release_group"),
            "mb_albumid": mb_albumid,
            "album": result.get("release_title"),
            "artist": result.get("release_artist"),
            # B5/F7: the canonical album-artist MBID, so the F7 artist-
            # contradiction check and the Option C embedded-artist
            # corroboration have a target to compare against.
            "mb_albumartistid": _s(mb.get("release_artist_id")),
        },
        items=candidates,
        mb_tracks=mb_tracks,
    )
    decision_dict = matching_decision.to_dict()
    # The old tracklist-heuristic gate_ok and the new MatchingDecision are
    # both required, not either/or: a candidate that only satisfies the
    # tracklist heuristic but that MatchingDecision marks review_required
    # (e.g. no resolved Release Group ID, or track-identity conflicts) must
    # not authorize the destructive action just because `conflicts` happens
    # to be empty. `action_allowed` (never `conflicts` alone) is the single
    # field that may ever authorize automatic/destructive action here; a
    # review-required candidate stays visible in the result (via
    # `matching_decision`) but `ok` reflects automatic-action authority
    # only.
    tracklist_ok = gate_ok
    recovery_mode = bool(result.get("recovery_mode"))
    # In recovery mode the deterministic per-recording proof is the SOLE
    # authority (ADR-0003): a single-track recovery is authorized only when
    # every staged file is proven to be a requested missing recording of the
    # existing album's own release -- never by the tracklist-ratio heuristic
    # or the whole-album decision alone. Outside recovery mode the proof stays
    # a fallback the whole-album decision falls through to (unchanged).
    if recovery_mode or not decision_dict.get("action_allowed"):
        if not decision_dict.get("action_allowed"):
            gate_ok = False
        if existing_album_id and wanted_tracks and decision_dict.get("conflicts"):
            # A conflict in the whole-album decision is evidence; never proven past.
            result["missing_track_proof"] = {"ok": False, "reason_code": "identity_conflict", "files": []}
            if recovery_mode:
                gate_ok = False
        elif existing_album_id and wanted_tracks:
            proof_file_hits = [(str(p), _file_acoustid_hits(p)) for p in audio_files]
            # Measured per-file durations (SECONDS) for the deterministic-
            # metadata-slot tier: engine/candidate length where present, else
            # the fpcalc-measured duration captured during fingerprinting.
            proof_durations: Dict[str, float] = {
                _s(c.get("path")): float(c.get("length") or 0.0)
                for c in candidates if float(c.get("length") or 0.0) > 0
            }
            proof_durations.update({p: d for p, d in file_measured_durations.items() if d > 0})
            # Option C: the two independent corroborators are PRODUCED by the
            # integrations folder readers -- the slskd sidecar's ORIGINAL pre-
            # rename download names and each staged file's EMBEDDED MB tags --
            # keyed to the SAME staged abs paths as proof_file_hits/audio_files.
            # On the production local-scan recovery path nothing stamps these
            # onto the candidate rows, so source them here from the readers
            # (authoritative); the pinned contract field names
            # ("title","mb_releasegroupid","mb_albumartistid","mb_artistid",
            # "mb_recording_id","track","disc") are produced verbatim by
            # acoustid_service. Any candidate-carried
            # values (engine-inspection topology) only fill gaps. Both the
            # original-name title and the embedded-tag set must corroborate the
            # target for a NO_RESULT file to slot-auto-insert; the F7 guard
            # still fails a contradicting embedded RG/artist closed to review.
            # Absent evidence stays absent (fresh download, no tags / no
            # sidecar) -> the slot cannot fire -> manual review.
            proof_original_names: Dict[str, str] = dict(
                original_download_names_for_folder(folder_path))
            proof_embedded_ids: Dict[str, Dict[str, str]] = {
                p: emb
                for p, emb in embedded_identity_map_for_folder(folder_path).items()
                if emb
            }
            for c in candidates:
                cpath = _s(c.get("path"))
                orig = _s(c.get("original_name")).strip()
                if orig:
                    proof_original_names.setdefault(cpath, orig)
                if cpath in proof_embedded_ids:
                    continue
                emb: Dict[str, str] = {}
                if _s(c.get("embedded_title")).strip():
                    emb["title"] = _s(c.get("embedded_title")).strip()
                if _s(c.get("embedded_release_group_id")).strip():
                    emb["mb_releasegroupid"] = _s(c.get("embedded_release_group_id")).strip()
                if _s(c.get("embedded_artist_id")).strip():
                    emb["mb_albumartistid"] = _s(c.get("embedded_artist_id")).strip()
                # F1-RECID / F1-POSITION: carry any engine-inspected recording id
                # and embedded position so the same conflict/position gates apply
                # on this gap-fill path too.
                if _s(c.get("embedded_recording_id") or c.get("mb_recording_id")).strip():
                    emb["mb_recording_id"] = _s(c.get("embedded_recording_id") or c.get("mb_recording_id")).strip().lower()
                if _s(c.get("embedded_track")).strip():
                    emb["track"] = _s(c.get("embedded_track")).strip()
                if _s(c.get("embedded_disc")).strip():
                    emb["disc"] = _s(c.get("embedded_disc")).strip()
                if emb:
                    proof_embedded_ids[cpath] = emb
            proof = _missing_track_recording_proof(
                proof_file_hits,
                mb_tracks=mb_tracks,
                wanted_tracks=wanted_tracks,
                existing_recordings=existing_recordings,
                album_row=album_row,
                release_id=mb_albumid,
                release_group_id=_s(result.get("release_group")),
                release_title=_s(result.get("release_title")),
                release_artist=_s(result.get("release_artist")),
                release_artist_id=_s(mb.get("release_artist_id")),
                unfingerprintable=unfingerprintable,
                file_durations=proof_durations,
                file_original_names=proof_original_names,
                file_embedded_ids=proof_embedded_ids,
            )
            result["missing_track_proof"] = {k: v for k, v in proof.items() if k != "matching_decision"}
            if proof["ok"]:
                gate_ok = True
                decision_dict = proof["matching_decision"]
                if recovery_mode and recovery_carrier_rec:
                    # Supplemental duration tolerance (carrier expected ms vs
                    # measured seconds). An AcoustID-proven recording whose
                    # file length disagrees is likely a truncated/wrong copy;
                    # keep it for review rather than merge it.
                    dur_conflicts = _recovery_duration_conflicts(
                        proof.get("files") or [], proof_file_hits, candidates, recovery_carrier_rec)
                    if dur_conflicts:
                        gate_ok = False
                        result["missing_track_proof"]["ok"] = False
                        result["missing_track_proof"]["reason_code"] = "duration_conflict"
                        result["missing_track_proof"]["duration_conflicts"] = dur_conflicts
            elif recovery_mode:
                gate_ok = False
        elif recovery_mode:
            # Carrier-bound folder with no provable scope (no expected tracks
            # or no existing album): cannot auto-verify -> keep for review.
            gate_ok = False

    # req-5: name which preflight surface this actually is, so a targeted
    # recovery is never read as a full-album incompleteness rejection. The
    # four surfaces are distinct checks, not one "N/9 matched" headline:
    #   - single_track_recovery : carrier-pinned missing-slot fill; authority
    #     is the per-recording proof, judged against the expected missing
    #     track(s), NOT the full release tracklist.
    #   - existing_album_fill   : subset import into an existing album.
    #   - new_full_album        : a whole release being identified fresh.
    expected_missing = len(wanted_tracks or [])
    if recovery_mode:
        preflight_mode = "single_track_recovery"
    elif existing_album_id and audio_files and len(audio_files) < expected:
        preflight_mode = "existing_album_fill"
    else:
        preflight_mode = "new_full_album"
    recovery_scope: Dict[str, Any] = {}
    if recovery_mode:
        proof_rec = result.get("missing_track_proof") or {}
        recovery_scope = {
            "expected_missing": expected_missing,
            "staged_audio": len(audio_files),
            "verified": len(proof_rec.get("files") or []),
            "existing_album_id": int(existing_album_id or 0),
        }
    result.update({
        "ok": gate_ok,
        "tracklist_ok": bool(tracklist_ok),
        "preflight_mode": preflight_mode,
        "recovery_scope": recovery_scope,
        "matches": matches,
        "min_required": min_required,
        "max_audio_allowed": max_audio_allowed,
        "too_many_extras": too_many_extras,
        "match_ratio": round(match_ratio, 3),
        "source_match_ratio": round(source_match_ratio, 3),
        "oversized_subset_complete": bool(oversized_subset),
        "examples": best_lines,
        "release_group_id": decision_dict.get("release_group_id", ""),
        "matching_decision": decision_dict,
    })
    if recovery_mode and recovery_carrier_rec:
        # Record what was proven into the carrier (HOOK contract): verified
        # files advance to 'verifying'; anything uncertain stays staged for
        # review. Best-effort -- never changes the preflight outcome.
        _record_carrier_preflight_evidence(recovery_carrier_rec, result)
    return result


def _preflight_rejection_reason(pre: Optional[Dict[str, Any]]) -> str:
    """The real reason a folder preflight refused a release, for logs and review.

    A tracklist that matched can still be refused by the identity decision
    (artist conflict, no fingerprint evidence, ...): say that, never
    "rejected by folder tracklist: 2/2 matched"."""
    pre = pre or {}
    if pre.get("ok"):
        return ""
    if _s(pre.get("error")).strip():
        return _s(pre.get("error")).strip()
    counts = f"{pre.get('matches', 0)}/{pre.get('expected', 0)} track(s) matched"
    proof = pre.get("missing_track_proof") or {}
    if proof.get("reason_code") and not proof.get("ok"):
        # A missing-track fill: the per-track proof is the decision, not the
        # whole-album one (which never sees fingerprints, so it always reads
        # "acoustid_unavailable" -- misleading when AcoustID answered).
        refused = proof.get("refused_file") or {}
        return (f"missing-track proof refused ({proof['reason_code']}"
                + (f": {refused.get('file')}: {refused.get('detail')}" if refused
                   else f"; {_preflight_identity_refusal(pre)}") + ")")
    if not pre.get("tracklist_ok"):
        return f"folder tracklist: {counts}"
    return f"identity not verified ({_preflight_identity_refusal(pre)}), {counts}"


def _preflight_identity_refused_text(pre: Dict[str, Any], release_label: str) -> str:
    """One sentence for "tracklist passed, identity refused", shared by the
    review queue and the AI suggestion note so both read the same."""
    counts = f"{pre.get('matches', 0)}/{pre.get('expected') or '?'} tracks"
    return (f"The folder tracklist matched {counts} of the {release_label}, but the "
            f"identity was not verified: {_preflight_identity_refusal(pre)}.")


def _preflight_identity_refusal(pre: Dict[str, Any]) -> str:
    """Why the identity decision refused a preflight whose tracklist passed:
    the decision codes plus fingerprint context, without the track count."""
    decision = pre.get("matching_decision") or {}
    codes = [*(decision.get("conflicts") or []),
             *[w for w in (decision.get("warnings") or []) if _s(w).startswith("acoustid_")]]
    reason = ", ".join(codes) or _s(decision.get("reason_code")) or "review_required"
    if pre.get("acoustid_mismatch"):
        reason += "; AcoustID points to a different release"
    if "acoustid_unavailable" in codes:
        reason += "; no fingerprint evidence for these tracks"
        if not acoustid_api_key():
            reason += " (AcoustID not configured: set ACOUSTID_API_KEY)"
    return reason


def _preflight_review_reason(preflight: Optional[Dict[str, Any]],
                             default_reason: str) -> str:
    if not preflight:
        return default_reason

    matches = int(preflight.get("matches") or 0)
    expected = int(preflight.get("expected") or 0)
    audio_count = int(preflight.get("audio_count") or 0)
    min_required = int(preflight.get("min_required") or 0)
    release_title = _s(preflight.get("release_title")).strip()
    release_artist = _s(preflight.get("release_artist")).strip()
    folder_artist = _s(preflight.get("folder_artist")).strip()
    error = _s(preflight.get("error")).strip()

    release_label = "selected MusicBrainz release"
    if release_title or release_artist:
        release_name = " - ".join([v for v in (release_artist, release_title) if v])
        release_label = f"selected MusicBrainz release ({release_name})"

    if preflight.get("tracklist_ok") and not preflight.get("ok") and not error:
        # The tracklist passed; the identity decision refused it (F2).
        return (f"{_preflight_identity_refused_text(preflight, release_label)} "
                "Review the identity evidence before importing.")

    # req-5: a targeted missing-track recovery is judged against the expected
    # missing slot(s), never the whole release tracklist. Do not lead with
    # "only 2/9 matched" -- that framing is a full-album incompleteness
    # rejection and is wrong for a recovery whose scope is the 2 missing tracks.
    if preflight.get("preflight_mode") == "single_track_recovery":
        scope = preflight.get("recovery_scope") or {}
        want = int(scope.get("expected_missing") or 0)
        got = int(scope.get("verified") or 0)
        staged = int(scope.get("staged_audio") or audio_count)
        head = (f"Missing-track recovery for the {release_label}: verified "
                f"{got} of {want} expected missing track(s) from {staged} staged file(s).")
        detail = _preflight_rejection_reason(preflight)
        return f"{head} {('Held for review: ' + detail + '.') if detail else 'Held for review.'}".strip()

    parts: List[str] = []
    if preflight.get("oversized_subset_complete"):
        parts.append(_preflight_oversized_subset_summary(preflight))
    if expected or audio_count:
        parts.append(
            f"Rejected {release_label}: only {matches}/{expected or '?'} "
            f"release track(s) matched {audio_count} folder audio file(s)."
        )
    if min_required:
        parts.append(f"At least {min_required} matching track(s) were required.")
    if error:
        parts.append(error)
    if preflight.get("artist_ok") is False:
        artist_label = " / ".join([v for v in (folder_artist, release_artist) if v])
        if artist_label:
            parts.append(f"Artist check also failed ({artist_label}).")
        else:
            parts.append("Artist check also failed.")
    if preflight.get("acoustid_mismatch"):
        top_release = _s(preflight.get("acoustid_top_release")).strip()
        top_hits = int(preflight.get("acoustid_top_hits") or 0)
        target_hits = int(preflight.get("acoustid_target_hits") or 0)
        if top_release:
            parts.append(
                "AcoustID fingerprint mismatch: "
                f"selected release had {target_hits} hit(s), while release "
                f"{top_release} had {top_hits} hit(s)."
            )
        else:
            parts.append("AcoustID fingerprint mismatch against the selected release.")
    parts.append(
        "This looks like a mixed, mislabeled, or wrong-release folder. "
        "Choose a release whose tracklist matches the folder before retagging."
    )
    return " ".join(parts) if parts else default_reason


_disc_cache: Dict[str, Any] = {}        # artist_name → MB discography result


_disc_cache_lock = threading.Lock()


_disc_cache_discogs: Dict[str, Any] = {}    # artist → Discogs discography result (TTL: _DISC_CACHE_TTL)


_disc_cache_discogs_lock = threading.Lock()


def _invalidate_lib_cache(paths=None):
    """A library change. The Library snapshot keeps being served and a
    background job updates only the folders that changed: the ones in
    ``paths`` when the caller names them, plus every folder whose Beets items
    moved, appeared or went away, plus every top-level folder whose date
    changed (backend/library_snapshot.py). Never a full walk."""
    try:
        library_cache.mark_changed(paths)
    except Exception:
        pass
    try:
        with _disc_cache_lock:
            _disc_cache.clear()
    except Exception:
        pass
    try:
        with _disc_cache_discogs_lock:
            _disc_cache_discogs.clear()
    except Exception:
        pass


def _fast_album_mb_health_fields(tracks: List[Dict[str, Any]],
                                 expected_track_count: int,
                                 missing_count: int = 0) -> Dict[str, Any]:
    """Local-only MB health fields for /api/library.

    This avoids hundreds of MusicBrainz requests during a library load. Exact
    selected-release alignment still comes from /api/albums/<id>/mb-completeness.
    """
    # A Beets row whose file is on disk under another root (C7) is not missing from the release.
    imported_rows = [t for t in tracks if is_file_present(t)]
    imported_count = len(imported_rows)
    expected = int(expected_track_count or 0)
    derived_missing = max(0, expected - imported_count) if expected else 0
    mbids = [
        _s(t.get("mb_trackid") or "").strip().lower()
        for t in imported_rows
        if _s(t.get("mb_trackid") or "").strip()
    ]
    duplicate_rows = sum(max(0, count - 1) for count in Counter(mbids).values())
    blanks = sum(
        1 for t in imported_rows
        if not _s(t.get("mb_trackid") or "").strip()
    )
    extra_count = max(0, imported_count - expected) if expected else 0
    duplicates = max(0, duplicate_rows - extra_count)
    return {
        "mb_missing_count": max(int(missing_count or 0), derived_missing),
        "extra_track_count": extra_count,
        "mb_trackid_missing_count": blanks,
        "mb_trackid_mismatch_count": 0,
        "mb_duplicate_recording_id_count": duplicates,
        "mb_repairable_count": blanks,
        "mb_health_source": "local",
    }


_OPENAI_BASE_URL = "https://api.openai.com/v1"
_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


def _ai_provider() -> Tuple[str, str]:
    """(base URL, API key) for outbound AI requests. A key is only paired
    with a URL it belongs to (#523):

    - AI_BASE_URL unset: OPENAI_API_KEY -> OpenAI, else OPENROUTER_API_KEY ->
      OpenRouter, else AI_API_KEY -> OpenAI (the documented default URL).
    - AI_BASE_URL on api.openai.com: OPENAI_API_KEY, else AI_API_KEY.
    - AI_BASE_URL on openrouter.ai: OPENROUTER_API_KEY, else AI_API_KEY.
    - any other AI_BASE_URL: AI_API_KEY.
    OPENROUTER_API_KEY never goes anywhere but openrouter.ai, and
    OPENAI_API_KEY never anywhere but api.openai.com (#535: the legacy
    fallback to OPENAI_API_KEY for other URLs is gone). No key goes to an
    OpenAI/OpenRouter URL unless the URL is https (#535).
    """
    openai_key = os.environ.get("OPENAI_API_KEY", "").strip()
    openrouter_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    generic_key = os.environ.get("AI_API_KEY", "").strip()
    base_url = os.environ.get("AI_BASE_URL", "").strip().rstrip("/")
    if not base_url:
        if openai_key:
            return _OPENAI_BASE_URL, openai_key
        if openrouter_key:
            return _OPENROUTER_BASE_URL, openrouter_key
        return _OPENAI_BASE_URL, generic_key
    try:
        parts = urllib.parse.urlsplit(base_url)
        # "api.openai.com." is the same host as "api.openai.com" (#535).
        host = "." + (parts.hostname or "").rstrip(".").lower()
    except ValueError:
        # Unparseable (e.g. NFKC-invalid netloc). Never send a key there, and
        # never surface the error: its text quotes the netloc, password included.
        return base_url, ""
    # Any key for the OpenAI/OpenRouter hosts only over https (#535).
    https = parts.scheme.lower() == "https"
    if host.endswith(".api.openai.com"):
        return base_url, (openai_key or generic_key) if https else ""
    if host.endswith(".openrouter.ai"):
        return base_url, (openrouter_key or generic_key) if https else ""
    return base_url, generic_key


class _AiKey(str):
    """An AI API key plus the base URL it was resolved for. Callers read the
    key once and the endpoint later; carrying the URL with the key means an
    AI_BASE_URL saved in between can't receive the old key (#523 F3)."""
    base_url = ""


def _ai_api_key() -> str:
    """The API key for outbound AI requests; see _ai_provider(). Pass it to
    _ai_model_and_endpoint() so the request goes to the URL it belongs to."""
    base_url, key = _ai_provider()
    bound = _AiKey(key)
    bound.base_url = base_url
    return bound


def _ai_model_and_endpoint(default_model: str, api_key: Optional[str]) -> Tuple[str, str]:
    """Resolve (model, chat-completions URL) for an outbound AI request from
    the same AI_MODEL/AI_BASE_URL environment variables the System page's
    "AI & LLM Services" section displays as live, effective settings.

    Before this, every AI call site hardcoded its own literal model string
    and "https://api.openai.com/v1/chat/completions" URL -- the System page
    could show AI_MODEL=some-other-model / AI_BASE_URL=https://openrouter.ai/...
    as "configured" while every real AI request silently ignored both and
    always talked to OpenAI's gpt-4o/gpt-4o-mini. The URL is the one
    `api_key` (from _ai_api_key()) was resolved for; without a bound key it
    is resolved now.

    `default_model` preserves each call site's own historical choice
    (gpt-4o for higher-stakes album/folder matching, gpt-4o-mini for
    cheaper lookups like genre) when AI_MODEL is not set.
    """
    model = os.environ.get("AI_MODEL", "").strip() or default_model
    base_url = getattr(api_key, "base_url", "") or _ai_provider()[0]
    return model, f"{base_url}/chat/completions"


def _compact_preflight(preflight: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not preflight:
        return None
    return {
        "ok": preflight.get("ok", False),
        # Lets consumers tell "tracklist failed" from "identity refused" (D04).
        "tracklist_ok": bool(preflight.get("tracklist_ok", preflight.get("ok", False))),
        "matches": int(preflight.get("matches") or 0),
        "expected": int(preflight.get("expected") or 0),
        "audio_count": int(preflight.get("audio_count") or 0),
        "min_required": int(preflight.get("min_required") or 0),
        "match_ratio": round(_preflight_match_ratio(preflight), 3),
        "source_match_ratio": preflight.get("source_match_ratio", 0),
        "artist_ok": bool(preflight.get("artist_ok", True)),
        "artist_score": preflight.get("artist_score", 0),
        "too_many_extras": bool(preflight.get("too_many_extras")),
        "oversized_subset_complete": bool(preflight.get("oversized_subset_complete")),
        "acoustid_mismatch": bool(preflight.get("acoustid_mismatch")),
        "acoustid_target_hits": int(preflight.get("acoustid_target_hits") or 0),
        "acoustid_top_release": preflight.get("acoustid_top_release", ""),
        "acoustid_top_hits": int(preflight.get("acoustid_top_hits") or 0),
        "acoustid_release_hits": dict(preflight.get("acoustid_release_hits") or {}),
        "release_title": preflight.get("release_title", ""),
        "release_artist": preflight.get("release_artist", ""),
        "release_group": preflight.get("release_group", ""),
        "error": preflight.get("error", ""),
        "examples": (preflight.get("examples") or [])[:5],
        # SEC-002 Wave 14: without this, the authoritative MatchingDecision
        # computed by _folder_release_preflight is silently dropped here and
        # never reaches the Import Review auto-import gate downstream.
        "release_group_id": preflight.get("release_group_id", ""),
        "matching_decision": preflight.get("matching_decision") or {},
        # The per-track proof that decided a missing-track fill (why it refused).
        "missing_track_proof": preflight.get("missing_track_proof") or {},
    }


def _album_preflight_folder(album, tracks: List[Any]) -> str:
    try:
        album_dir = _get_album_item_dir(album).strip()
        if album_dir:
            album_path = Path(album_dir)
            if not album_path.is_absolute():
                album_path = MUSIC_ROOT / album_path
            return str(album_path)
    except Exception:
        pass
    for track in tracks:
        path_text = _s(getattr(track, "path", "")).strip()
        if not path_text:
            continue
        try:
            path = Path(path_text)
            if not path.is_absolute():
                path = MUSIC_ROOT / path
            return str(path.parent)
        except Exception:
            continue
    return ""


def _match_tracks_from_mb(mb_albumid: str, album_db_id, log: list,
                          zero_unmatched: bool = False,
                          target_tracks: Optional[List[Dict[str, Any]]] = None) -> int:
    """Sync the album's tracks from the MB release through the
    album_mb_track_repair_v1 engine transaction (Beets ``mbsync`` over the
    adapter; never a direct database write, never a Recording ID from text or
    position). See ``_match_tracks_from_mb_shared`` for the full contract,
    including ``zero_unmatched`` and the return value (number of items
    matched; negative on failure)."""
    return _match_tracks_from_mb_shared(
        mb_albumid,
        album_db_id,
        log,
        zero_unmatched,
        target_tracks=target_tracks,
    )


def _match_tracks_from_mb_shared(mb_albumid: str, album_db_id, log: list,
                                 zero_unmatched: bool = False,
                                 target_tracks: Optional[List[Dict[str, Any]]] = None) -> int:
    """Shared MB track matcher used by import/repair after preflight.

    ARCH-003 Wave 33 continuation: migrated from raw local
    UPDATE items/UPDATE albums SQL onto album_mb_track_repair_v1 (through
    composite_workflows). The family now runs Beets ``mbsync``, which never
    assigns Recording IDs from text or position (MI-18), so no AcoustID
    cross-check is requested (#261 N-7).

    allow_establish_release_group/stamp_release_metadata are always
    requested here: this function always stamped mb_releasegroupid
    whenever the release had one (the engine's repair_identity_mismatch
    guard now checks it) and always stamped year/country.

    Return-value contract preserved for this function's 6 real callers,
    3 of which check `matched < 0` and raise/abort on it: -1 means the
    MusicBrainz lookup itself genuinely failed (network/API error, no
    engine "code" at all -- the same signal this function's own MB fetch
    failure used to produce); 0-or-more means the engine ran the request
    to completion, whatever it decided (matched some tracks, decided
    there was nothing to do, or refused for a specific, named reason --
    e.g. target_tracks entirely absent from the release, a real identity
    conflict). None of app.py's other 3 callers key off any value beyond
    `< 0`, only log it.
    """
    payload: Dict[str, Any] = {
        "album_id": int(album_db_id or 0),
        "mb_albumid": mb_albumid,
        "allow_establish_release_group": True,
        "stamp_release_metadata": True,
    }
    if target_tracks:
        payload["target_tracks"] = target_tracks
    if zero_unmatched:
        payload["zero_unmatched"] = True

    try:
        plan_res = composite_workflows.plan_album_mb_track_repair(payload)
    except Exception as ex:
        log.append(f"  MB fetch warning: {ex}")
        return -1

    if not plan_res.get("ok"):
        code = plan_res.get("code") or ""
        error_text = str(plan_res.get("error") or "")
        if not code:
            # The engine's MB-lookup-failure path returns {"ok": False,
            # "error": ...} with no "code" at all -- the one case that
            # must still map to -1 (refuse to proceed), matching every
            # real caller's own `matched < 0` check.
            log.append(f"  MB fetch warning: {error_text or 'MusicBrainz release lookup failed'}")
            return -1
        log.append(f"  {error_text or 'MB track repair planning failed'}")
        return 0

    op_id = plan_res.get("operation_id")
    if not op_id:
        log.append("  " + str(plan_res.get("message") or "No MusicBrainz recording IDs needed safe repair."))
        return 0

    updated = int(plan_res.get("updated") or 0)
    conflicts = int(plan_res.get("conflicts") or 0)
    acoustid_rejected = int(plan_res.get("acoustid_rejected") or 0)
    zero_planned = int(plan_res.get("zero_unmatched_rows") or 0)
    log.append(
        f"  MB release match: {updated} track(s) to repair, {conflicts} conflict(s) "
        f"requiring review, {acoustid_rejected} AcoustID-rejected fuzzy match(es)"
        + (f", {zero_planned} unmatched item(s) to zero" if zero_unmatched else "")
    )

    try:
        apply_res = composite_workflows.apply_album_mb_track_repair(op_id, write_tags=True)
    except Exception as ex:
        log.append(f"  DB write warning: {ex}")
        return 0
    if not apply_res.get("ok"):
        log.append(f"  DB write warning: {apply_res.get('error') or 'apply failed'}")
        return 0

    log.append(f"  Updated {updated} item(s) in DB with MB track data.")
    return updated


_ALBUM_MB_SUGGESTIONS_FILE = Path("/config/album_mb_suggestions.json")


# ── Clean: album track validation ────────────────────────────────────────────

_ALBUM_TRACK_PREFIX_RE = re.compile(
    r'^(?:.*?\s+[-–—]\s+)?(?:\d+|%\w+\{[^}]+\})\s*[-–—\.]\s*',
    re.IGNORECASE,
)


_ALBUM_TRACK_ANNOT_RE = re.compile(
    r'\s*[\(\[]\s*(?:ft\.|feat\.|with\b|prod\.?|produced\s+by|remix|edit|remaster|radio|live|'
    r'acoustic|album\s+version|single\s+version|original\s+version|explicit\s+album\s+version|'
    r'clean\s+version|version|bonus|instrumental|deluxe|explicit|clean|official|'
    r'lyrics?|letra\s+oficial|hq(?:\s+audio)?|hd|audio|video|mv).*?[\)\]]\s*',
    re.IGNORECASE,
)


_ALBUM_TRACK_UNCLOSED_RE = re.compile(r'\s*[\(\[](?!.*[\)\]]).*$')


def _album_track_feature_variants(value: str) -> List[str]:
    """Return title candidates with normal and glued feature suffixes removed."""
    try:
        return _canonical_track_feature_variants(value)
    except NameError:
        from backend.matching import track_feature_variants as _fallback_features
        return _fallback_features(value)


def _album_track_parenthetical_alias_variants(value: str) -> List[str]:
    """Return conservative title aliases such as "Money (That's What I Want)" -> "Money"."""
    try:
        return _canonical_track_parenthetical_alias_variants(value)
    except NameError:
        from backend.matching import track_parenthetical_alias_variants as _fallback_alias
        return _fallback_alias(value)


def _album_track_path_prefixes(path: str) -> List[str]:
    """Normalized artist/album prefixes that may be embedded in track titles."""
    raw_path = _s(path).replace("\\", "/")
    if not raw_path:
        return []
    for marker in (
        str(MUSIC_ROOT).rstrip("/") + "/",
        # Layout suffixes, not roots: "/media/music/" also matches any
        # "<prefix>/media/music/" path and splits it at the same place.
        "/media/music/",
        "/torrents/music/",
        "/downloads/music/",
        "/download/music/",
    ):
        if marker in raw_path:
            raw_path = raw_path.split(marker, 1)[1]
            break
    parts = [p for p in raw_path.split("/") if p]
    prefixes: List[str] = []

    def _prefix_candidates(value: str) -> List[str]:
        text = _s(value).strip()
        if not text:
            return []
        candidates = [text]
        no_year = re.sub(r"\s*[\(\[]\d{4}[\)\]]\s*$", "", text).strip()
        if no_year and no_year != text:
            candidates.append(no_year)
        no_mbid = re.sub(
            r"\s*[\{\(\[]\s*[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\s*[\}\)\]]\s*$",
            "",
            text,
            flags=re.I,
        ).strip()
        if no_mbid and no_mbid != text:
            candidates.append(no_mbid)
        numeric_alias_base = no_mbid or no_year or text
        no_leading_number = re.sub(r"^\s*\d+[\s._-]+", "", numeric_alias_base).strip()
        if no_leading_number and no_leading_number != numeric_alias_base:
            candidates.append(no_leading_number)
        try:
            bare_artist = _artist_folder_name_without_mbid(text)
        except Exception:
            bare_artist = ""
        if bare_artist and bare_artist != text:
            candidates.append(bare_artist)
        return candidates

    if len(parts) >= 2:
        prefixes.extend(_prefix_candidates(parts[0]))
        prefixes.extend(_prefix_candidates(parts[1]))
    if len(parts) >= 1:
        stem = Path(parts[-1]).stem
        # A path template like "Artist - Album - 00 - Artist Title" can still
        # leave the artist at the start of the title after numeric prefixes are stripped.
        file_parts = [p.strip() for p in re.split(r"\s+[-–—]\s*|\s*[-–—]\s+", stem) if p.strip()]
        if file_parts:
            prefixes.extend(_prefix_candidates(file_parts[0]))
    out: List[str] = []
    seen: set = set()
    for prefix in prefixes:
        norm = _album_track_norm(prefix)
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def _album_track_title_variants(title: str, path: str = "") -> List[str]:
    raw_values = [_s(title).strip()]
    if path:
        raw_values.append(Path(_s(path)).stem)
    for raw in list(raw_values):
        cleaned = _strip_track_filename_id_suffix(raw)
        if cleaned and cleaned not in raw_values:
            raw_values.append(cleaned)
    variants: List[str] = []
    seen: set = set()
    path_prefixes = _album_track_path_prefixes(path)
    for raw in raw_values:
        if not raw:
            continue
        candidates = [raw]
        parts = [p.strip() for p in re.split(r"\s+[-–—]\s*|\s*[-–—]\s+", raw) if p.strip()]
        if len(parts) > 1:
            for idx in range(1, len(parts)):
                candidates.append(" - ".join(parts[idx:]))
            candidates.append(parts[-1])
        stripped = raw
        for _ in range(3):
            nxt = _ALBUM_TRACK_PREFIX_RE.sub("", stripped).strip()
            if nxt == stripped:
                break
            stripped = nxt
            candidates.append(stripped)
        expanded_candidates: List[str] = []
        for cand in candidates:
            expanded_candidates.append(cand)
            stripped_cand = cand
            for _ in range(3):
                nxt = _ALBUM_TRACK_PREFIX_RE.sub("", stripped_cand).strip()
                if nxt == stripped_cand:
                    break
                stripped_cand = nxt
                expanded_candidates.append(stripped_cand)
        feature_candidates: List[str] = []
        for cand in expanded_candidates:
            feature_candidates.extend(_album_track_feature_variants(cand) or [cand])
        alias_candidates: List[str] = []
        for cand in feature_candidates:
            alias_candidates.append(cand)
            alias_candidates.extend(_album_track_parenthetical_alias_variants(cand))
        for cand in alias_candidates:
            bare = _ALBUM_TRACK_UNCLOSED_RE.sub(
                "", _ALBUM_TRACK_ANNOT_RE.sub("", cand)
            ).strip()
            for val in (cand, bare):
                norm = _album_track_norm(val)
                norm_options = [norm] if norm else []
                for prefix in path_prefixes:
                    if norm == prefix:
                        continue
                    if norm.startswith(prefix + " "):
                        norm_options.append(norm[len(prefix):].strip())
                for opt in norm_options:
                    if opt and opt not in seen:
                        seen.add(opt)
                        variants.append(opt)
    return variants


def _mb_release_tracklist_cache_path(mb_albumid: str) -> Optional[Path]:
    # SEC-002 CodeQL repository-wide closure finding: this previously
    # lowercased/stripped mb_albumid with no format check at all before
    # joining it onto _MB_RELEASE_TRACKLIST_CACHE_DIR -- unlike the sibling
    # release-art cache (_release_art_cache_info/_release_art_download),
    # which anchors on _RELEASE_ART_MBID_RE before ever touching a path.
    # _fetch_mb_release_tracklist() has ~28 call sites across this file;
    # rather than audit every one for whether its mb_albumid ultimately
    # traces to attacker-controlled text, validate here at the single
    # shared cache-path builder both the read and write sides funnel
    # through -- a value that isn't a real MusicBrainz UUID can never
    # reach the filesystem, and a real MBID has an identical resolved
    # path either way, so this is a pure hardening with no behavior
    # change for any legitimate caller.
    if not _is_valid_mb_uuid(mb_albumid):
        return None
    release_id = _s(mb_albumid).strip().lower()
    return _MB_RELEASE_TRACKLIST_CACHE_DIR / release_id[:2] / f"{release_id}.json"


def _mb_release_tracklist_read_disk(mb_albumid: str, now: float, *,
                                    any_age: bool = False) -> Optional[Dict[str, Any]]:
    """The disk copy while it is fresh, or at any age with ``any_age``
    (stale-if-error: only when MusicBrainz could not be asked)."""
    if _MB_RELEASE_TRACKLIST_DISK_CACHE_TTL <= 0:
        return None
    cache_path = _mb_release_tracklist_cache_path(mb_albumid)
    if cache_path is None:
        return None
    try:
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        payload = cached.get("payload")
        ts = float(cached.get("ts") or 0)
        # Entries without release_artist were fetched without artist-credits
        # (before that inc was added), and entries without beets_release
        # before the target preview needed Beets' artist names; both are refetched.
        if (isinstance(payload, dict) and payload.get("release_artist")
                and payload.get("beets_release")
                and (any_age or (now - ts) < _MB_RELEASE_TRACKLIST_DISK_CACHE_TTL)):
            return copy.deepcopy(payload)
    except Exception:
        pass
    return None


def _mb_release_tracklist_write_disk(mb_albumid: str, payload: Dict[str, Any]) -> None:
    if _MB_RELEASE_TRACKLIST_DISK_CACHE_TTL <= 0:
        return
    cache_path = _mb_release_tracklist_cache_path(mb_albumid)
    if cache_path is None:
        return
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = cache_path.with_suffix(f".{os.getpid()}.tmp")
        tmp_path.write_text(
            json.dumps({"ts": time.time(), "payload": payload}, ensure_ascii=False),
            encoding="utf-8",
        )
        tmp_path.replace(cache_path)
    except Exception:
        pass


def _beets_release_artist(credits: Any) -> Dict[str, str]:
    """The release artist strings Beets' MusicBrainz source builds
    (beetsplug.musicbrainz _flatten_artist_credit, without aliases):
    ``artist`` from each credited artist's canonical name, ``artist_credit``
    from the credit text, joinphrases kept. Beets writes ``artist`` to
    albumartist unless its ``artist_credit`` option is on."""
    artist, credit, first_id = [], [], ""
    for el in credits or []:
        if not isinstance(el, dict):
            continue
        data = el.get("artist") if isinstance(el.get("artist"), dict) else {}
        join = _s(el.get("joinphrase"))
        artist += [_s(data.get("name")), join]
        credit += [_s(el.get("name") or data.get("name")), join]
        first_id = first_id or _s(data.get("id")).strip().lower()
    return {"artist": "".join(artist), "artist_credit": "".join(credit), "artist_id": first_id}


def _beets_release_media(media: Any) -> List[Dict[str, Any]]:
    """Per medium, what Beets' MusicBrainz source needs to number tracks:
    the position, format and track count, plus the tracks it treats
    specially (pregap, data and video tracks) so a preview can tell when
    its numbering would differ."""
    out = []
    for m in media or []:
        if not isinstance(m, dict):
            continue
        tracks = m.get("tracks") or []
        out.append({
            "position": int(m.get("position") or 0),
            "format": _s(m.get("format")),
            "track_count": int(m.get("track-count") or len(tracks)),
            "special_tracks": int(bool(m.get("pregap"))) + len(m.get("data-tracks") or [])
            + sum(1 for t in tracks if isinstance(t, dict) and (t.get("recording") or {}).get("video")),
        })
    return out


def _cached_mb_release_tracklist(mb_albumid: str) -> Optional[Dict[str, Any]]:
    """The cached release (memory, then disk) with Beets' artist names, or
    None. Never calls MusicBrainz."""
    mb_albumid = (mb_albumid or "").strip().lower()
    if not _MB_UUID_RE.match(mb_albumid):
        return None
    now = time.time()
    with _MB_RELEASE_TRACKLIST_CACHE_LOCK:
        cached = _MB_RELEASE_TRACKLIST_CACHE.get(mb_albumid)
        if cached and (now - float(cached.get("ts") or 0)) < _MB_RELEASE_TRACKLIST_CACHE_TTL:
            payload = cached.get("payload") or {}
            if payload.get("beets_release"):
                return copy.deepcopy(payload)
    return _mb_release_tracklist_read_disk(mb_albumid, now)


def _fetch_mb_release_tracklist(mb_albumid: str, log: Optional[List[str]] = None) -> Dict[str, Any]:
    mb_albumid = (mb_albumid or "").strip().lower()
    if not _MB_UUID_RE.match(mb_albumid):
        return {"ok": False, "error": "Invalid MusicBrainz release ID", "tracks": []}
    now = time.time()
    with _MB_RELEASE_TRACKLIST_CACHE_LOCK:
        cached = _MB_RELEASE_TRACKLIST_CACHE.get(mb_albumid)
        if (cached and (now - float(cached.get("ts") or 0)) < _MB_RELEASE_TRACKLIST_CACHE_TTL
                and (cached.get("payload") or {}).get("beets_release")):
            return copy.deepcopy(cached.get("payload") or {})
    disk_cached = _mb_release_tracklist_read_disk(mb_albumid, now)
    if disk_cached is not None:
        with _MB_RELEASE_TRACKLIST_CACHE_LOCK:
            _MB_RELEASE_TRACKLIST_CACHE[mb_albumid] = {
                "ts": now,
                "payload": copy.deepcopy(disk_cached),
            }
        return disk_cached
    mb_url = (f"https://musicbrainz.org/ws/2/release/{mb_albumid}"
              "?inc=recordings+release-groups+artist-credits&fmt=json")
    req = _ur.Request(
        mb_url,
        headers={"User-Agent": "BeetsWebControl/1.0 (beets-webcontrol)"}
    )
    from backend.provider_boundary import ProviderOutcome, ProviderResult, call_with_retry

    def _once():
        with provider_boundary.opened("musicbrainz", req, timeout=30, max_attempts=1) as resp:
            return ProviderResult("musicbrainz", ProviderOutcome.CONFIRMED, data=json.loads(resp.read()))

    fetched = call_with_retry("musicbrainz", _once, max_attempts=3, base_backoff=1.5)
    if fetched.outcome != ProviderOutcome.CONFIRMED:
        # 404 is an answer (no such release); everything else means MusicBrainz
        # could not be asked -- reported as such, never as "no tracks".
        outcome = ProviderOutcome.NO_RESULT if fetched.status_code == 404 else fetched.outcome
        if outcome in provider_boundary.RETRYABLE:
            # Stale-if-error: MusicBrainz is down, throttling or timing out,
            # so an expired copy beats no tracklist. A definitive answer (404,
            # other 4xx) or an auth/policy failure never falls back to it.
            stale = _mb_release_tracklist_read_disk(mb_albumid, now, any_age=True)
            if stale is not None:
                if log is not None:
                    log.append(f"  MusicBrainz lookup {outcome.value}; using the stored tracklist.")
                _app_logger.warning("MusicBrainz release lookup %s; serving the stored copy", outcome.value)
                stale["stale"] = True
                with _MB_RELEASE_TRACKLIST_CACHE_LOCK:
                    # Held for the memory TTL so an outage is not retried on every call.
                    _MB_RELEASE_TRACKLIST_CACHE[mb_albumid] = {"ts": now, "payload": copy.deepcopy(stale)}
                return stale
        if log is not None:
            log.append(f"  MB fetch failed: MusicBrainz lookup {outcome.value}.")
        _app_logger.error("MusicBrainz release lookup failed: %s", outcome.value)
        return {"ok": False, "error": "MusicBrainz lookup failed.", "tracks": [], "outcome": outcome.value}
    mb_data: Dict[str, Any] = fetched.data or {}

    release_artist_info = _playlist_artist_credit_info(mb_data.get("artist-credit") or [])
    release_artist = release_artist_info.get("albumartist", "")

    tracks: List[Dict[str, Any]] = []
    for medium in mb_data.get("media", []) or []:
        disc_num = int(medium.get("position") or 1)
        for trk in medium.get("tracks", []) or []:
            rec = trk.get("recording") or {}
            title = _s(trk.get("title") or rec.get("title") or "").strip()
            tracks.append({
                "track": int(trk.get("position") or 0),
                "disc": disc_num,
                "title": title,
                "title_norm": _album_track_norm(title),
                "mb_trackid": _s(rec.get("id", "")).strip().lower(),
                "duration_ms": int(trk.get("length") or rec.get("length") or 0),
                "disambiguation": _s(rec.get("disambiguation") or "").strip(),
            })
    release_group = mb_data.get("release-group") or {}
    result = {
        "ok": bool(tracks),
        "error": "" if tracks else "MusicBrainz release has no tracks",
        "outcome": "confirmed" if tracks else "no_result",
        "tracks": tracks,
        "release_title": _s(mb_data.get("title", "")).strip(),
        "release_artist": release_artist,
        "beets_release": {**_beets_release_artist(mb_data.get("artist-credit") or []),
                          "media": _beets_release_media(mb_data.get("media") or [])},
        "release_artist_id": release_artist_info.get("mb_albumartistid", ""),
        "release_artistids": release_artist_info.get("mb_albumartistids", ""),
        "release_group": release_group.get("id", ""),
        "release_group_primary_type": _s(release_group.get("primary-type", "")).strip(),
        "release_group_secondary_types": [
            _s(value).strip() for value in (release_group.get("secondary-types") or []) if _s(value).strip()
        ],
        "country": _s(mb_data.get("country", "")).strip(),
        "date": _s(mb_data.get("date", "")).strip(),
    }
    if result.get("ok"):
        payload_copy = copy.deepcopy(result)
        with _MB_RELEASE_TRACKLIST_CACHE_LOCK:
            _MB_RELEASE_TRACKLIST_CACHE[mb_albumid] = {
                "ts": time.time(),
                "payload": payload_copy,
            }
        _mb_release_tracklist_write_disk(mb_albumid, payload_copy)
    return result


def _album_track_score(item: Dict[str, Any], mb_trk: Dict[str, Any]) -> float:
    try:
        return _canonical_album_track_score(item, mb_trk)
    except NameError:
        from backend.matching import album_track_score as _fallback_score
        return _fallback_score(item, mb_trk)


def _best_album_track_match(item: Dict[str, Any], mb_tracks: List[Dict[str, Any]]) -> Dict[str, Any]:
    try:
        return _canonical_best_album_track_match(item, mb_tracks)
    except NameError:
        from backend.matching import best_album_track_match as _fallback_best
        return _fallback_best(item, mb_tracks)



def _version_match_fn_for_release(mb: Dict[str, Any]):
    """The version-aware matcher for one release. On a live release
    (release-group secondary type "Live") the track titles usually carry no
    "(live)" suffix, so the live qualifier tells nothing there and is ignored;
    every other version qualifier still separates recordings."""
    types = {_s(t).strip().casefold() for t in (mb.get("release_group_secondary_types") or [])}
    ignore = frozenset({"live"}) if "live" in types else frozenset()
    return lambda item, mb_tracks: _version_aware_album_track_match(item, mb_tracks, ignore)


def _version_aware_album_track_match(item: Dict[str, Any], mb_tracks: List[Dict[str, Any]],
                                     ignore: frozenset = frozenset()) -> Dict[str, Any]:
    """``_best_album_track_match`` for owned-versus-missing counts: without a
    recording-ID match, a local file only fills a position of the same
    version. An instrumental, live, a cappella, remix, clean or edit file is a
    different recording, so it never makes the original count as owned (nor
    the reverse); the title score strips these qualifiers."""
    best = _best_album_track_match(item, mb_tracks)
    if int(best.get("idx", -1)) < 0 or best.get("exact_mbid"):
        return best
    # Only the song part of the local title: a filename-style "Artist - Album -
    # 05 - Title" title must not take "live" from an album such as LONG.LIVE.A$AP.
    # The whole title counts too, so "Live Wire - Part 2" still has its own "live".
    raw = _s(item.get("title")) or Path(_s(item.get("path"))).stem

    def markers(title: str) -> frozenset:
        return _version_markers(title) - ignore

    own = {markers(raw), markers(re.split(r"\s[-–—]\s", raw)[-1])}
    if markers(_s((best.get("track") or {}).get("title"))) in own:
        return best
    same = [i for i, trk in enumerate(mb_tracks) if markers(_s(trk.get("title"))) in own]
    if not same:
        return {"idx": -1, "track": {}, "score": 0.0, "title_score": 0.0, "exact_mbid": False}
    sub = _best_album_track_match(item, [mb_tracks[i] for i in same])
    if int(sub.get("idx", -1)) >= 0:
        sub["idx"] = same[int(sub["idx"])]
    return sub

def _ai_review_album_track_candidates(album_info: Dict[str, Any],
                                      mb_tracks: List[Dict[str, Any]],
                                      candidates: List[Dict[str, Any]],
                                      log: Optional[List[str]] = None) -> Dict[str, Any]:
    api_key = _ai_api_key()
    if not api_key:
        return {"status": "skipped", "error": "OPENAI_API_KEY not configured"}
    if not candidates:
        return {"status": "skipped", "error": "No candidates"}

    mb_line_parts: List[str] = []
    for t in mb_tracks[:80]:
        disc_num = int(t.get("disc") or 1)
        track_num = int(t.get("track") or 0)
        title_text = _s(t.get("title") or "")
        mb_track_id = _s(t.get("mb_trackid") or "")
        mb_line_parts.append(f"{disc_num}.{track_num:02d} {title_text} [{mb_track_id}]")
    mb_lines = "\n".join(mb_line_parts)
    cand_lines = "\n".join(
        f'id={c["id"]} track={c.get("disc", 1)}.{int(c.get("track") or 0):02d} '
        f'title={c.get("title", "")!r} file={c.get("filename", "")!r} '
        f'best_mb={((c.get("best_mb") or {}).get("disc", 1))}.'
        f'{int((c.get("best_mb") or {}).get("track") or 0):02d} '
        f'{(c.get("best_mb") or {}).get("title", "")!r} score={c.get("score", 0)} '
        f'fingerprint={(c.get("fingerprint") or {}).get("status", "")}'
        for c in candidates
    )
    prompt = (
        "You are checking whether files in a Beets album belong to the exact "
        "MusicBrainz release. Use the MusicBrainz track list as the source of truth.\n\n"
        f"Album artist: {album_info.get('artist','')}\n"
        f"Album: {album_info.get('album','')}\n"
        f"MusicBrainz release ID: {album_info.get('mb_albumid','')}\n\n"
        f"MUSICBRAINZ TRACK LIST:\n{mb_lines}\n\n"
        f"QUESTIONABLE LIBRARY ITEMS:\n{cand_lines}\n\n"
        "For each questionable item, choose:\n"
        "- remove: clearly from another album or not on this release\n"
        "- keep: clearly a valid version of a listed MusicBrainz track\n"
        "- review: uncertain\n"
        "Do not remove only because punctuation, featured-artist text, or spelling differs.\n"
        'Return ONLY JSON: {"decisions":[{"id":123,"action":"remove|keep|review",'
        '"confidence":"high|medium|low","reason":"short reason",'
        '"matched_track":"disc.track or empty"}]}'
    )
    _track_review_schema = {
        "type": "object",
        "properties": {
            "decisions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id":            {"type": "integer"},
                        "action":        {"type": "string", "enum": ["remove", "keep", "review"]},
                        "confidence":    {"type": "string", "enum": ["high", "medium", "low"]},
                        "reason":        {"type": "string"},
                        "matched_track": {"type": "string"},
                    },
                    "required": ["id", "action", "confidence", "reason", "matched_track"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["decisions"],
        "additionalProperties": False,
    }
    _ai_model, _ai_endpoint = _ai_model_and_endpoint("gpt-4o-mini", api_key)
    req_body = json.dumps({
        "model": _ai_model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.0,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "track_review", "strict": True, "schema": _track_review_schema},
        },
    }).encode()
    try:
        req = _ur.Request(
            _ai_endpoint,
            data=req_body,
            headers={"Authorization": f"Bearer {api_key}",
                     "Content-Type": "application/json"},
        )
        with provider_boundary.opened("ai", req, timeout=45) as resp:
            data = json.loads(resp.read())
        msg = (data.get("choices") or [{}])[0].get("message") or {}
        if msg.get("refusal"):
            return {"status": "error", "error": f"AI refusal: {msg['refusal'][:100]}"}
        parsed = json.loads(msg["content"])
        decisions = parsed.get("decisions", []) if isinstance(parsed, dict) else []
        return {"status": "used", "decisions": decisions}
    except urllib.error.HTTPError as exc:
        # IA-15: provider error bodies can echo (partial) API keys; report the
        # status only and never read the body into logs or the job result.
        exc.close()
        if log is not None:
            log.append(f"  AI review failed: AI provider HTTP {exc.code}")
        return {"status": "error", "error": f"AI provider HTTP {exc.code}"}
    except Exception as ex:
        safe = _redact_security_text(ex)
        if log is not None:
            log.append(f"  AI review failed: {safe}")
        return {"status": "error", "error": safe}


#: MI-4: the only evidence that may propose removing a track from an album is a
#: canonical AcoustID CONFLICT whose top hit scores at least this (0-100).
_INTEGRITY_REMOVE_MIN_FINGERPRINT_SCORE = 80.0


def _scan_album_track_integrity(album_row: Dict[str, Any], *,
                                use_ai: bool,
                                use_fingerprint: bool,
                                fingerprint_limit: int,
                                log: List[str]) -> Optional[Dict[str, Any]]:
    aid = int(album_row["id"])
    album_title = _s(album_row.get("album", "")).strip()
    album_artist = _s(album_row.get("albumartist", "")).strip()
    mb_albumid = _s(album_row.get("mb_albumid", "")).strip().lower()
    mb_rg = _s(album_row.get("mb_releasegroupid", "")).strip().lower()
    if not mb_albumid and mb_rg:
        mb_albumid = _resolve_release_group_to_release(mb_rg, log)
    if not mb_albumid:
        return None

    mb = _fetch_mb_release_tracklist(mb_albumid, log)
    if not mb.get("ok"):
        return {
            "album_id": aid, "artist": album_artist, "album": album_title,
            "mb_albumid": mb_albumid, "error": mb.get("error") or "MB lookup failed",
            "remove_candidates": [], "review_candidates": [],
        }
    mb_tracks = mb["tracks"]

    try:
        raw_items = composite_workflows.find_all_items_by_album_id(aid)
        rows = sorted(
            raw_items,
            key=lambda it: (
                int(it.get("disc") or 1),
                int(it.get("track") or 0),
                _s(it.get("title") or ""),
                int(it.get("id") or 0),
            )
        )
    except Exception as ex:
        log.append(f"  DB read failed for album_id {aid}: {ex}")
        return None

    items: List[Dict[str, Any]] = []
    for row in rows:
        path = _s(row["path"])
        items.append({
            "id": int(row["id"]),
            "title": _s(row["title"]),
            "track": int(row["track"] or 0),
            "disc": int(row["disc"] or 1),
            "path": path,
            "abs_path": _album_item_abs_path(path),
            "filename": Path(_s(path)).name,
            "mb_trackid": _s(row["mb_trackid"]).strip().lower(),
            "length": float(row["length"] or 0),
        })

    if not items:
        return None

    expected_count = len(mb_tracks)
    actual_count = len(items)
    do_fingerprint = bool(use_fingerprint and actual_count <= max(1, fingerprint_limit))
    if use_fingerprint and not do_fingerprint:
        log.append(f"  Skipping fingerprint pass: {actual_count} tracks exceeds limit {fingerprint_limit}")

    records: List[Dict[str, Any]] = []
    for item in items:
        best = _best_album_track_match(item, mb_tracks)
        mb_best = best.get("track") or {}
        score = round(float(best.get("score") or 0.0), 3)
        fp: Dict[str, Any] = {"status": "skipped"}
        decision = "keep"
        reason = "Matched MusicBrainz track list"
        # MI-4: title similarity alone never proposes removal.
        if score < 0.62:
            decision = "review"
            reason = "No MusicBrainz track title is close enough (review; titles alone never remove a track)"
        elif score < 0.90:
            decision = "review"
            reason = "Fuzzy MusicBrainz match needs review"

        if do_fingerprint:
            fp = _album_track_fingerprint_check(item, mb_tracks)
            if fp.get("status") == AcoustIDStatus.CONFLICT:
                cand = fp.get("candidate") or {}
                cand_score = float(cand.get("score") or 0)
                if cand_score <= 1.0:
                    cand_score *= 100.0
                points_to = ("Audio fingerprint points to "
                             f"{cand.get('artist','')} - {cand.get('title','')}".strip(" -"))
                # MI-4: only a canonical fingerprint CONFLICT at score >= 80
                # may propose removal; a weaker conflict goes to review.
                if cand_score >= _INTEGRITY_REMOVE_MIN_FINGERPRINT_SCORE:
                    decision = "remove"
                    reason = points_to
                else:
                    decision = "review"
                    reason = f"{points_to} (fingerprint score {cand_score:.0f} below "                             f"{_INTEGRITY_REMOVE_MIN_FINGERPRINT_SCORE:.0f}; review)"
            elif fp.get("status") == AcoustIDStatus.AMBIGUOUS and decision == "keep" and score < 0.96:
                decision = "review"
                reason = "Fingerprint did not confirm the MusicBrainz recording"

        records.append({
            **item,
            "decision": decision,
            "reason": reason,
            "score": score,
            "exact_mbid": bool(best.get("exact_mbid")),
            "best_idx": int(best.get("idx", -1)),
            "best_mb": {
                "disc": int(mb_best.get("disc") or 1),
                "track": int(mb_best.get("track") or 0),
                "title": mb_best.get("title", ""),
                "mb_trackid": mb_best.get("mb_trackid", ""),
            } if mb_best else {},
            "fingerprint": fp,
        })

    grouped: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for rec in records:
        if rec["best_idx"] >= 0 and rec["decision"] != "remove" and rec["score"] >= 0.74:
            grouped[rec["best_idx"]].append(rec)

    def _collision_rank(path: str) -> int:
        m = re.search(r"\.(\d+)$", Path(path).stem)
        return int(m.group(1)) if m else 0

    for group in grouped.values():
        if len(group) <= 1:
            continue
        group.sort(key=lambda r: (
            0 if (r.get("fingerprint") or {}).get("status") == AcoustIDStatus.CONFIRMED else 1,
            0 if r.get("exact_mbid") else 1,
            -float(r.get("score") or 0),
            _collision_rank(r.get("path", "")),
            int(r.get("id") or 0),
        ))
        for extra in group[1:]:
            # Mapping to the same MB track is not same-recording proof:
            # duplicates leave only through the reviewed duplicate cleanup.
            extra["decision"] = "review"
            extra["reason"] = "Possible duplicate of the same MusicBrainz track (review; use duplicate cleanup)"

    review_records = [r for r in records if r["decision"] == "review"]
    ai_status: Dict[str, Any] = {"status": "skipped", "error": ""}
    if use_ai and review_records:
        ai_status = _ai_review_album_track_candidates(
            {"artist": album_artist, "album": album_title, "mb_albumid": mb_albumid},
            mb_tracks,
            review_records[:40],
            log,
        )
        decisions = {
            int(d.get("id")): d for d in ai_status.get("decisions", [])
            if str(d.get("id", "")).isdigit()
        }
        for rec in review_records:
            d = decisions.get(rec["id"])
            if not d:
                continue
            action = _s(d.get("action", "")).lower()
            conf = _s(d.get("confidence", "")).lower()
            if action == "remove" and conf in {"high", "medium"}:
                # MI-4: AI is untrusted; it can only annotate a review.
                rec["decision"] = "review"
                rec["reason"] = "AI suggests removal (review): " + _s(d.get("reason", "")).strip()
            elif action == "keep" and conf == "high":
                rec["decision"] = "keep"
                rec["reason"] = "AI review kept: " + _s(d.get("reason", "")).strip()
            else:
                rec["reason"] = "AI review uncertain: " + _s(d.get("reason", "")).strip()
            rec["ai"] = d

    keep_records = [r for r in records if r["decision"] == "keep"]
    local_match_ratio = (len(keep_records) / actual_count) if actual_count else 0.0
    low_album_match = actual_count >= 3 and local_match_ratio < 0.25
    if low_album_match:
        log.append(
            f"  Low album-level MB match: {len(keep_records)}/{actual_count} "
            "local track(s) confidently match; uncertain tracks stay in review (never auto-removed)."
        )
        for rec in records:
            if rec["decision"] == "review":
                rec["reason"] = (
                    rec["reason"] + "; album-level MusicBrainz match is also low -- check the selected release"
                )

    remove_candidates = [r for r in records if r["decision"] == "remove"]
    review_candidates = [r for r in records if r["decision"] == "review"]
    if not remove_candidates and not review_candidates and actual_count == expected_count:
        return None

    return {
        "album_id": aid,
        "artist": album_artist,
        "album": album_title,
        "mb_albumid": mb_albumid,
        "mb_url": f"https://musicbrainz.org/release/{mb_albumid}",
        "expected_count": expected_count,
        "actual_count": actual_count,
        "keep_count": len([r for r in records if r["decision"] == "keep"]),
        "local_match_ratio": round(local_match_ratio, 3),
        "low_album_match": low_album_match,
        "remove_candidates": remove_candidates,
        "review_candidates": review_candidates,
        "ai_status": ai_status,
        "fingerprint_checked": do_fingerprint,
        "release_title": mb.get("release_title", ""),
    }


def _album_mb_match_plan(album_id: int, mb_albumid: str,
                         log: Optional[List[str]] = None) -> Dict[str, Any]:
    mb_albumid = _s(mb_albumid).strip().lower()
    mb = _fetch_mb_release_tracklist(mb_albumid, log)
    if not mb.get("ok"):
        raise RuntimeError(mb.get("error") or "MusicBrainz release lookup failed")
    mb_tracks = mb.get("tracks") or []
    if not mb_tracks:
        raise RuntimeError("MusicBrainz release has no tracks")

    try:
        raw_items = composite_workflows.find_all_items_by_album_id(album_id)
        rows = sorted(
            raw_items,
            key=lambda it: (
                int(it.get("disc") or 1),
                int(it.get("track") or 0),
                _s(it.get("title") or ""),
                int(it.get("id") or 0),
            )
        )
    except Exception as ex:
        raise RuntimeError(f"Could not read album tracks: {ex}")

    items: List[Dict[str, Any]] = []
    for row in rows:
        path = _s(row["path"])
        items.append({
            "id": int(row["id"]),
            "title": _s(row["title"]),
            "track": int(row["track"] or 0),
            "disc": int(row["disc"] or 1),
            "path": path,
            "filename": Path(path).name,
            "mb_trackid": _s(row["mb_trackid"]).strip().lower(),
            "length": float(row["length"] or 0),
        })

    def _match_with_fingerprint_guard(item: Dict[str, Any],
                                      tracks: List[Dict[str, Any]]) -> Dict[str, Any]:
        best = _best_album_track_match(item, tracks)
        if int(best.get("idx", -1)) >= 0:
            fp = _album_track_fingerprint_check(item, tracks)
            if fp.get("status") == AcoustIDStatus.CONFIRMED:
                return best
            if fp.get("status") == AcoustIDStatus.CONFLICT:
                return {
                    "idx": -1,
                    "track": {},
                    "score": 0.0,
                    "title_score": 0.0,
                    "exact_mbid": False,
                }
            if (
                best.get("exact_mbid")
                and float(best.get("title_score") or 0) < _MB_TRACK_REPAIR_MATCH_THRESHOLD
            ):
                return {
                    "idx": -1,
                    "track": {},
                    "score": 0.0,
                    "title_score": 0.0,
                    "exact_mbid": False,
                }
        return best

    return build_album_match_plan(
        album_id=int(album_id),
        mb_albumid=mb_albumid,
        release_title=mb.get("release_title", ""),
        items=items,
        mb_tracks=mb_tracks,
        match_fn=_match_with_fingerprint_guard,
        file_exists_fn=lambda path: Path(_album_item_abs_path(path)).exists(),
        threshold=_MB_TRACK_PREFLIGHT_MATCH_THRESHOLD,
    )


def _album_mb_completeness(album_id: int, mb_override: str = "",
                           log: Optional[List[str]] = None) -> Dict[str, Any]:
    try:
        album_row = composite_workflows.get_album(album_id)
    except Exception as ex:
        raise RuntimeError(f"Could not read album {album_id}: {ex}")
    if not album_row:
        raise RuntimeError(f"Album {album_id} not found")

    album_title = _s(album_row["album"]).strip()
    album_artist = _s(album_row["albumartist"]).strip()
    caller_override = _s(mb_override).strip().lower()
    mb_albumid = (caller_override or _s(album_row["mb_albumid"])).strip().lower()
    mb_rg = _s(album_row["mb_releasegroupid"]).strip().lower()
    if not mb_albumid and mb_rg:
        mb_albumid = _resolve_release_group_to_release(
            mb_rg, log if log is not None else [], year=str(album_row["year"] or ""))
    if not mb_albumid:
        raise RuntimeError("Album does not have a MusicBrainz release ID")

    mb = _fetch_mb_release_tracklist(mb_albumid, log)
    if not mb.get("ok"):
        raise RuntimeError(mb.get("error") or "MusicBrainz release lookup failed")
    # SEC-002 Wave 14: a caller-supplied mb_albumid override is release-edition
    # evidence only, not album-family identity -- reject it outright rather
    # than silently repairing tracks against a different release family than
    # the one already established for this album (mirrors the RGID-equality
    # guard build_album_matching_decision/_album_cleanup_merge_plan already
    # enforce elsewhere; deliberately narrow rather than a full retrofit of
    # this pre-existing, unrelated repair workflow).
    if caller_override and mb_rg:
        candidate_rg = _s(mb.get("release_group") or "").strip().lower()
        if candidate_rg and candidate_rg != mb_rg:
            raise RuntimeError(
                "Requested release belongs to a different Release Group than "
                "this album's established identity; refusing repair."
            )
    mb_tracks = mb["tracks"]

    try:
        raw_items = composite_workflows.find_all_items_by_album_id(album_id)
        rows = sorted(
            raw_items,
            key=lambda it: (
                int(it.get("disc") or 1),
                int(it.get("track") or 0),
                _s(it.get("title") or ""),
                int(it.get("id") or 0),
            )
        )
    except Exception as ex:
        raise RuntimeError(f"Could not read album tracks: {ex}")

    items: List[Dict[str, Any]] = []
    for row in rows:
        path = _s(row["path"])
        items.append({
            "id": int(row["id"]),
            "title": _s(row["title"]),
            "track": int(row["track"] or 0),
            "disc": int(row["disc"] or 1),
            "path": path,
            "filename": Path(path).name,
            "mb_trackid": _s(row["mb_trackid"]).strip().lower(),
            "length": float(row["length"] or 0),
        })

    alignment = summarize_mb_track_alignment(
        items,
        mb_tracks,
        match_fn=_version_match_fn_for_release(mb),
        file_exists_fn=lambda item: (
            not _album_item_abs_path(item.get("path", ""))
            or Path(_album_item_abs_path(item.get("path", ""))).exists()
        ),
        threshold=_MB_TRACK_PREFLIGHT_MATCH_THRESHOLD,
        repair_threshold=_MB_TRACK_REPAIR_MATCH_THRESHOLD,
    )

    return {
        "ok": True,
        "album_id": album_id,
        "album": album_title or mb.get("release_title", ""),
        "artist": album_artist,
        "year": int(str(album_row["year"] or "0")[:4] or 0),
        "mb_albumid": mb_albumid,
        "mb_url": f"https://musicbrainz.org/release/{mb_albumid}",
        "expected_count": alignment["expected_count"],
        "actual_count": alignment["actual_count"],
        "extra_count": alignment["extra_count"],
        "extra_track_count": alignment["extra_count"],
        "extra_items": alignment["extra_items"][:25],
        "in_library": alignment["in_library"],
        "missing_count": alignment["missing_count"],
        "percent": alignment["percent"],
        "tracks": alignment["tracks"],
        "missing": alignment["missing"],
        "mb_missing_count": alignment["missing_count"],
        "mb_trackid_missing_count": alignment["mb_trackid_missing_count"],
        "mb_trackid_mismatch_count": alignment["mb_trackid_mismatch_count"],
        "mb_duplicate_recording_id_count": alignment.get("mb_duplicate_recording_id_count", 0),
        "duplicate_recording_groups": alignment.get("duplicate_recording_groups", [])[:25],
        "mb_repairable_count": alignment["mb_repairable_count"],
        "mb_health_source": "musicbrainz",
        "release_title": mb.get("release_title", ""),
    }


def _remove_album_track_items(album_id: int, item_ids: List[int], *,
                              dry_run: bool,
                              delete_files: bool = False,
                              clean_empty_folders: bool = False,
                              log: List[str],
                              approved_by: str = "") -> Dict[str, Any]:
    """Take operator-selected tracks out of one album through the engine
    quarantine (track_quarantine_v1): the rows leave the library, the files
    are KEPT in the engine quarantine and a rollback restores both.

    Files are never deleted here, whatever ``delete_files`` says (the flag is
    accepted for API compatibility and reported as quarantine). A live run
    needs ``approved_by`` -- the caller's statement of the operator's explicit
    confirmation -- and is otherwise refused; the dry run only validates."""
    if not item_ids:
        return {"removed_db": 0, "deleted_files": 0, "quarantined_files": 0, "folders_removed": 0,
                "dry_run": dry_run, "file_action": "quarantine"}
    if not dry_run and not _s(approved_by).strip():
        raise RuntimeError("Track removal needs the operator's explicit confirmation; nothing was removed.")
    plan = composite_workflows.plan_track_quarantine(int(album_id), list(item_ids), create=not dry_run,
                                                     reason=_s(approved_by))
    if not plan.get("ok"):
        log.append(f"Track removal refused: {plan.get('error')}")
        for problem in plan.get("problems") or []:
            log.append(f"  item {problem.get('item_id')}: {problem.get('reason')}")
        raise RuntimeError(f"Track removal refused ({plan.get('code')}): {plan.get('error')}")
    entries = plan.get("items") or []
    if dry_run:
        for e in entries:
            log.append(f"  Would quarantine item {e['item_id']}: {Path(e['path']).name}")
        return {"removed_db": len(entries), "deleted_files": 0, "quarantined_files": len(entries),
                "folders_removed": 0, "dry_run": True, "album_deleted": False, "file_action": "quarantine"}
    store = composite_workflows.get_default_store()
    if store.transition(plan["operation_id"], "Preview", "Approved", metadata={"approved_by": _s(approved_by)}) is None:
        raise RuntimeError("Could not approve the track quarantine plan; nothing was removed.")
    applied = composite_workflows.apply_track_quarantine(plan["operation_id"])
    if not applied.get("ok"):
        raise RuntimeError(applied.get("error") or "; ".join(applied.get("verification_problems") or [])
                           or "Track quarantine did not verify.")
    _invalidate_lib_cache()
    _trigger_plex_refresh(log)
    log.append(f"Quarantined {len(entries)} track(s) of album {album_id} (files kept; rollback "
               f"available on transaction {plan['operation_id']}).")
    return {"removed_db": len(entries), "deleted_files": 0, "quarantined_files": len(entries),
            "folders_removed": 0, "dry_run": False, "album_deleted": False, "file_action": "quarantine",
            "operation_id": plan["operation_id"], "quarantine_id": applied.get("quarantine_id")}


_STAMP_UUID_IN_NAME_RE = re.compile(
    r'\s*(?:\{|\()[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?:\}|\))\s*$',
    re.IGNORECASE,
)


def _artist_folder_name_without_mbid(name: str) -> str:
    return _STAMP_UUID_IN_NAME_RE.sub("", _s(name)).strip() or _s(name).strip()


def _stamp_folder_for_item_path(
    raw_path: Any,
    root_abs: Path,
    music_root_abs: Path,
    folder_by_name: Dict[str, Path],
) -> Optional[Path]:
    text = _s(raw_path).replace("\\", "/").strip()
    if not text:
        return None
    path_value = Path(text)
    candidates = [path_value] if path_value.is_absolute() else [
        music_root_abs / text,
        root_abs / text,
    ]
    for candidate in candidates:
        try:
            rel = candidate.resolve(strict=False).relative_to(root_abs)
        except Exception:
            continue
        if rel.parts:
            folder = folder_by_name.get(rel.parts[0])
            if folder is not None:
                return folder
    if not path_value.is_absolute():
        parts = [p for p in text.split("/") if p]
        if parts:
            return folder_by_name.get(parts[0])
    return None


def _artist_folder_album_rows() -> List[Dict[str, Any]]:
    """Every item's path, album id and album-artist MBID, read through the
    adapter. composite_workflows.get_artist_folder_album_mbids() takes one
    folder and returns no paths, so this whole-library caller raised
    TypeError there (Clean All logged it on every run)."""
    items = beets_adapter.get_items()
    BeetsAdapter._require_item_paths(items)
    return [{"path": BeetsAdapter._decode_path(it.get("path")), "album_id": it.get("album_id"),
             "mb_albumartistid": it.get("mb_albumartistid")} for it in items]


def _stamp_artist_folder_album_mbid_counts(
    root: Path,
    folders: List[Path],
) -> Tuple[Dict[str, Dict[str, set]], Dict[str, int], str]:
    """Return distinct album counts by immediate artist folder and MB artist ID."""
    folder_by_name = {folder.name: folder for folder in folders}
    root_abs = root.resolve(strict=False)
    music_root_abs = Path(MUSIC_ROOT).resolve(strict=False)
    album_ids_by_folder: Dict[str, set] = {}
    mbid_album_ids_by_folder: Dict[str, Dict[str, set]] = {}
    try:
        rows = _artist_folder_album_rows()
    except Exception as ex:
        _app_logger.error("Artist folder MBID counts: engine call failed: %s", ex, exc_info=True)
        return {}, {}, _safe_inventory_error_message(ex)

    for row in rows:
        folder = _stamp_folder_for_item_path(
            row["path"],
            root_abs,
            music_root_abs,
            folder_by_name,
        )
        if folder is None:
            continue
        try:
            album_id = int(row["album_id"] or 0)
        except Exception:
            album_id = 0
        if not album_id:
            continue
        folder_key = str(folder)
        album_ids_by_folder.setdefault(folder_key, set()).add(album_id)
        aid = _s(row["mb_albumartistid"]).strip().lower()
        if _MB_UUID_RE.match(aid):
            mbid_album_ids_by_folder.setdefault(folder_key, {}).setdefault(aid, set()).add(album_id)

    album_totals = {
        folder_key: len(album_ids)
        for folder_key, album_ids in album_ids_by_folder.items()
    }
    return mbid_album_ids_by_folder, album_totals, ""


_MB_VARIOUS_ARTISTS_ID = "89ad4ac3-39f7-470e-963a-56509c546377"


def _playlist_artist_credit_info(credits: Any) -> Dict[str, str]:
    parts: List[str] = []
    ids: List[str] = []
    for credit in credits or []:
        if isinstance(credit, str):
            parts.append(credit)
            continue
        if not isinstance(credit, dict):
            continue
        artist_data = credit.get("artist") or {}
        name = _s(credit.get("name") or artist_data.get("name", "")).strip()
        artist_id = _s(artist_data.get("id") or "").strip().lower()
        joinphrase = _s(credit.get("joinphrase") or "")
        if name:
            parts.append(name)
        if _MB_UUID_RE.match(artist_id) and artist_id not in ids:
            ids.append(artist_id)
        if joinphrase:
            parts.append(joinphrase)
    albumartist = _normalize_albumartist("".join(parts).strip())
    if albumartist.casefold() == "various artists" and _MB_VARIOUS_ARTISTS_ID not in ids:
        ids.insert(0, _MB_VARIOUS_ARTISTS_ID)
    return {
        "albumartist": albumartist,
        "mb_albumartistid": ids[0] if ids else "",
        "mb_albumartistids": "; ".join(ids),
    }
