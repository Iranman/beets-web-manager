"""Multi-edition / multi-medium folder layout (WB-01 Q1b-D06). Pure rules.

One downloaded release folder can hold several editions or media of the same
Release Group side by side, for example 112 "Part III": ``CD 01``, ``CD 02``,
``12'' Vinyl 01``, ``12'' Vinyl 02`` and two loose files at the top. Beets only
merges ``Disc N`` / ``CD N`` subfolders into one album; it imports every other
subfolder (and the loose files) as its own album. Import All would therefore
create several partial or duplicate albums from one release, so such a folder
is a review decision, never a batch import.

``classify_layout`` decides from names and audio counts only; the caller reads
the filesystem.
"""

from __future__ import annotations

import re
from typing import Dict, List, Mapping, Optional

# The subfolder names Beets itself folds into their parent album (same rule as
# backend.ai_evidence_service._AI_EVIDENCE_DISC_FOLDER_RE).
# An audio-format word a ripper puts on (or under) a medium folder.
_FORMAT = r"(?:flac|mp3|alac|aac|m4a|ogg|opus|wav|aiff?|ape|wv|dsd|dsf)"
# ... plus an optional trailing format ("CD 01 [FLAC]"), which Beets still
# merges as a disc of the album (N4).
_DISC_RE = re.compile(rf"^(?:disc|cd|disk)\s*0*\d{{1,2}}(?:\s*[-_.]?\s*[\[(]?{_FORMAT}[\])]?)?$", re.I)
_FORMAT_FOLDER_RE = re.compile(rf"^[\[(]?{_FORMAT}[\])]?$", re.I)
# A medium folder NAME is exactly: an optional record size, a medium word, its
# number or side letter, and at most a trailing format word ("12'' Vinyl 01",
# "Side A", "SACD 1", "CD 02 [FLAC]"). Both ends are anchored, so a title
# that merely starts or ends with a medium word ("Side B Sessions", "Cd 2
# Remixes", "21 Savage - The Slaughter Tape (2015)") is never a medium.
_MEDIUM_NAME_RE = re.compile(
    r"""^(?:(?P<size>7|10|12)\s*(?:''|"|”|in(?:ch)?)?\s*)?"""
    r"(?P<kind>vinyl|lp|side|sacd|dvd|blu-?ray|cassette|tape|cd|disc|disk)"
    rf"\s*[-_.]?\s*(?:\d{{1,2}}|[a-d])(?:\s*[-_.]?\s*[\[(]?{_FORMAT}[\])]?)?$", re.I)
_VINYL_KINDS = frozenset({"vinyl", "lp", "side"})


def is_format_folder(name: str) -> bool:
    """True for a folder named only by an audio format (``FLAC``, ``[MP3]``),
    as in ``Album/CD 01/FLAC``: it belongs to the medium folder above it."""
    return bool(_FORMAT_FOLDER_RE.match((name or "").strip()))


def medium_kind(name: str) -> str:
    """``disc`` (a Beets-merged ``CD 1`` / ``Disc 02``), ``vinyl``, ``other``
    (SACD, DVD, cassette, ``CD 1 FLAC``) or ``""`` when ``name`` is not
    exactly one medium of a release. A medium needs a number or a side
    letter (``Vinyl Rip`` is not one). A name such as ``Tape 2`` or ``LP1``
    can also be an album title, so callers only treat it as a medium next
    to another medium folder (``classify_layout``, the batch folder walk)."""
    text = (name or "").strip()
    if not text:
        return ""
    if _DISC_RE.match(text):
        return "disc"
    m = _MEDIUM_NAME_RE.match(text)
    if not m:
        return ""
    return "vinyl" if (m.group("size") or m.group("kind").lower() in _VINYL_KINDS) else "other"


def classify_layout(root_audio_files: int, subfolders: Mapping[str, int]) -> Dict[str, object]:
    """``subfolders`` maps each direct subfolder name to its audio file count
    (recursive). Returns ``{"mixed", "parts", "root_audio_files", "kinds",
    "reason"}``; ``mixed`` is True when importing the folder as Beets would
    (one album per subfolder, loose files as another) could split one release
    into several albums:

    - medium subfolders next to loose audio files at the top, or
    - medium subfolders of two or more kinds (CD and vinyl), or
    - any medium subfolder Beets does not merge (vinyl, side, other media).

    Plain ``CD 1`` / ``CD 2`` folders with nothing at the top stay a normal
    multi-disc album (Beets merges them). A lone non-disc medium-like name
    (``Tape 2``, ``LP1``) is an album title, not a part (F5)."""
    parts: List[Dict[str, object]] = [
        {"name": name, "kind": medium_kind(name), "audio_files": int(count)}
        for name, count in sorted(subfolders.items()) if int(count or 0) > 0 and medium_kind(name)
    ]
    if len(parts) < 2:
        parts = [p for p in parts if p["kind"] == "disc"]
    kinds = sorted({str(p["kind"]) for p in parts})
    mixed = bool(parts) and (root_audio_files > 0 or len(kinds) > 1 or any(k != "disc" for k in kinds))
    reason = ""
    if mixed:
        names = ", ".join(str(p["name"]) for p in parts)
        loose = f", plus {root_audio_files} audio file(s) at the top level" if root_audio_files else ""
        reason = (f"This folder holds several editions or media of one release ({names}{loose}). "
                  "Beets would import each part as its own album, which can create duplicate or "
                  "incomplete albums. Choose the edition to import, move the other parts out of "
                  "this folder, then import it again.")
    return {"mixed": mixed, "parts": parts, "root_audio_files": int(root_audio_files), "kinds": kinds,
            "reason": reason}


def mixed_layout(root_audio_files: int, subfolders: Mapping[str, int]) -> Optional[Dict[str, object]]:
    """``classify_layout`` when the folder is mixed, else None."""
    layout = classify_layout(root_audio_files, subfolders)
    return layout if layout["mixed"] else None
