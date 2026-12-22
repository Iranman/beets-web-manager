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
from typing import Dict, List, Mapping, Optional, Tuple

# The subfolder names Beets itself folds into their parent album (same rule as
# backend.ai_evidence_service._AI_EVIDENCE_DISC_FOLDER_RE).
# An audio-format word a ripper puts on (or under) a medium folder.
_FORMAT = r"(?:flac|mp3|alac|aac|m4a|ogg|opus|wav|aiff?|ape|wv|dsd|dsf)"
# ... plus an optional trailing format ("CD 01 [FLAC]"), which Beets still
# merges as a disc of the album (N4).
# "Disc 1 of 2", "CD-1" and "CD_1" too (#894 QA B2). ASCII digits and case only,
# like Beets' own bytes patterns (N-a).
_DISC_RE = re.compile(rf"^(?:disc|cd|disk)\s*[-_.]?\s*0*\d{{1,3}}(?:\s*of\s*\d{{1,3}})?"
                      rf"(?:\s*[-_.]?\s*[\[(]?{_FORMAT}[\])]?)?$", re.I | re.A)
_FORMAT_FOLDER_RE = re.compile(rf"^[\[(]?{_FORMAT}[\])]?$", re.I | re.A)
# A medium folder NAME is exactly: an optional record size, a medium word, its
# number or side letter, and at most a trailing format word ("12'' Vinyl 01",
# "Side A", "SACD 1", "CD 02 [FLAC]"). Both ends are anchored, so a title
# that merely starts or ends with a medium word ("Side B Sessions", "Cd 2
# Remixes", "21 Savage - The Slaughter Tape (2015)") is never a medium.
_MEDIUM_NAME_RE = re.compile(
    r"""^(?:(?P<size>7|10|12)\s*(?:''|"|”|in(?:ch)?)?\s*)?"""
    r"(?P<kind>vinyl|lp|side|sacd|dvd|blu-?ray|cassette|tape|cd|disc|disk)"
    rf"\s*[-_.]?\s*(?:\d{{1,2}}|[a-d])(?:\s*[-_.]?\s*[\[(]?{_FORMAT}[\])]?)?$", re.I | re.A)
_VINYL_KINDS = frozenset({"vinyl", "lp", "side"})
# Beets 2.14 ``beets.importer.tasks._MULTIDISC_MARKERS`` / ``MULTIDISC_PATTERNS``
# (N2/N3): a folder name is the first of a multi-disc set when it matches one
# of these; its siblings join the set only when they start with the SAME
# prefix followed by a digit (case-insensitive).
_BEETS_MULTIDISC_PATTERNS = [re.compile(rf"^(.*{m}[\W_]*)\d", re.I | re.A)
                             for m in (r"dis[ck]", r"cd", r"cassette", r"digital\s+media", r"vinyl")]


def beets_merge_groups(names) -> List[List[str]]:
    """How Beets' ``albums_in_dir`` groups sibling folders: ``names`` (every
    non-hidden subfolder of one folder) in Beets' order (case-insensitive
    sort), split into runs Beets imports as ONE album each. A run starts at a
    name matching a multi-disc marker and continues while the next sibling
    starts with that name's prefix plus a digit, so ``CD1`` + ``CD2`` and
    ``Disc 1 of 2`` + ``Disc 2 of 2`` are one run, while ``cd1`` + ``DISC 2``
    or ``CD1`` + ``Disc 2`` are two. Every other folder is a run of its own.
    (Beets also keeps a run going through a disc folder's own subfolders;
    ``classify_unit`` refuses any audio nested there.)"""
    groups: List[List[str]] = []
    pat = None
    for name in sorted(names, key=str.lower):
        if pat is not None and pat.match(name):
            groups[-1].append(name)
            continue
        pat = None
        for marker in _BEETS_MULTIDISC_PATTERNS:
            m = marker.match(name)
            if m:
                pat = re.compile(rf"^{re.escape(m[1])}\d", re.I | re.A)
                break
        groups.append([name])
    return groups


# The markers above that name a DISC (not a vinyl side or a cassette): a set
# Beets merges through one of these is a multi-disc album candidate (#894 F2).
_DISC_MARKER_INDEXES = (0, 1, 3)


def disc_numbers(names, groups: Optional[List[List[str]]] = None) -> Dict[str, int]:
    """#894 F2: the disc number of each of ``names`` when Beets merges them
    all into ONE album through a disc marker (``CD1`` + ``CD2``,
    ``CD1 - Early Years`` + ``CD2 - Greatest Hits``, ``Album (Disc 1)`` +
    ``Album (Disc 2)``, ``Disc 1 - Studio`` + ``Disc 2 - Live``, ``CD1`` ..
    ``CD100``): the digits right after the shared prefix. Otherwise ``{}``."""
    wanted = set(names)
    if len(wanted) < 2:
        return {}
    for group in (groups if groups is not None else beets_merge_groups(wanted)):
        if not wanted <= set(group):
            continue
        for index, marker in enumerate(_BEETS_MULTIDISC_PATTERNS):
            m = marker.match(group[0])
            if m:
                if index not in _DISC_MARKER_INDEXES:
                    return {}
                prefix = len(m[1])
                return {n: int(re.match(r"\d+", n[prefix:], re.A).group()) for n in wanted}
        return {}
    return {}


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


def part_kind(name: str) -> str:
    """The kind of one audio-bearing subfolder: a medium kind
    (``medium_kind``), ``format`` (``FLAC``, ``MP3``) or ``folder``."""
    return medium_kind(name) or ("format" if is_format_folder(name) else "folder")


def classify_layout(root_audio_files: int, subfolders: Mapping[str, int]) -> Dict[str, object]:
    """INVARIANT D, the one rule batch discovery, Stage 1 and the import
    preview share. ``root_audio_files`` counts the folder's own audio (and
    links) at the top; ``subfolders`` maps each direct subfolder name to its
    recursive audio count. Returns ``{"action", "conflict", "mixed", "parts",
    "root_audio_files", "kinds", "reason"}``.

    ``action`` is what discovery does with the folder:

    - ``none``: no audio.
    - ``unit``: the folder is ONE import unit holding everything below it.
      Either it has no audio subfolder (a plain album), or the grouping is a
      release of several media: two or more medium/format subfolders, or
      any medium/format subfolder next to loose audio or other subfolders.
    - ``descend``: no loose audio and either one audio subfolder (a lone
      ``CD 1`` or ``Tape 2`` is its own album) or only plain subfolders (an
      artist folder): each subfolder is decided on its own.

    ``conflict`` is why Stage 1 refuses the folder as a unit (``mixed`` is
    True), so Beets never splits it into several albums or merges two:

    - ``mixed_editions``: medium/format subfolders that are not one plain
      multi-disc set (vinyl, sides, FLAC + MP3, two kinds), or loose audio
      next to them (112 "Part III").
    - ``ambiguous_layout``: loose audio next to other subfolders, medium
      subfolders next to other subfolders (``CD 1`` + ``CD 2`` + ``Bonus``),
      or several plain album subfolders handed over as one unit.

    A plain multi-disc album is two or more disc folders, nothing at the
    top, that Beets itself merges into one album (``beets_merge_groups``:
    ``CD 1`` + ``CD 2``, ``Disc 1 of 2`` + ``Disc 2 of 2``). Disc folders
    Beets would split (``CD1`` + ``Disc 2``) are ``ambiguous_layout``."""
    loose = int(root_audio_files or 0)
    parts: List[Dict[str, object]] = [
        {"name": name, "kind": part_kind(name), "audio_files": int(count)}
        for name, count in sorted(subfolders.items()) if int(count or 0) > 0
    ]
    grouped = [p for p in parts if p["kind"] != "folder"]
    plain = [p for p in parts if p["kind"] == "folder"]
    kinds = sorted({str(p["kind"]) for p in parts})
    part_names = {str(p["name"]) for p in parts}
    # Beets imports these audio folders as ONE album (N2/N3).
    groups = beets_merge_groups(subfolders)
    beets_one = len(parts) > 1 and any(part_names <= set(g) for g in groups)
    # Beets would merge some of these audio folders into one album (B2).
    beets_joins = any(len(part_names & set(g)) > 1 for g in groups)
    # #894 F2: a set Beets merges through a disc marker, with its disc numbers.
    numbers = disc_numbers(part_names, groups) if (not loose and beets_one) else {}
    action, conflict, verify = "unit", "", ""
    beets_split = beets_merge = same_disc = False
    if not parts:
        action = "unit" if loose else "none"
    elif numbers and len(set(numbers.values())) < len(numbers):
        # "CD1" + "CD1 (Bonus)", "Disc 2" + "Disc 2 Bonus": two folders are one disc.
        conflict, same_disc = "ambiguous_layout", True
    elif numbers:
        # One multi-disc album. Plain disc names ("CD1" + "CD2") are proven by
        # their names; titled ones ("CD1 - Early Years", "Cd 2 Remixes",
        # "Digital Media 1") must be proven by their tags before import
        # (import_identity.verify_disc_set, Stage 1 and Import with ID).
        verify = "conflicts" if kinds == ["disc"] else "evidence"
    elif not loose and (len(parts) == 1 or not grouped):
        if beets_joins:
            # "Cd 2 Remixes" + "Cd 3 Remixes", "Digital Media 1" + "Digital Media 2":
            # Beets merges them, but they are not plain disc folders (B2).
            beets_merge, conflict = True, "ambiguous_layout"
        else:
            action = "descend"
            if len(parts) > 1:
                conflict = "ambiguous_layout"  # several albums: only as a unit is it refused
    elif grouped and not plain and not loose:
        # Disc folders Beets would import as separate albums ("CD1" + "Disc 2").
        beets_split = kinds == ["disc"]
        conflict = "ambiguous_layout" if beets_split else "mixed_editions"
    elif grouped and not plain:
        conflict = "mixed_editions"
    else:
        conflict = "ambiguous_layout"
    reason = ""
    if conflict:
        names = ", ".join(str(p["name"]) for p in parts)
        extra = f", plus {loose} audio file(s) at the top level" if loose else ""
        if conflict == "mixed_editions":
            reason = (f"This folder holds several editions or media of one release ({names}{extra}). "
                      "Beets would import each part as its own album, which can create duplicate or "
                      "incomplete albums. Choose the edition to import, move the other parts out of "
                      "this folder, then import it again.")
        elif same_disc:
            reason = (f"Two of these folders are the same disc ({names}), so Beets would merge two copies "
                      "of a disc into one album. Choose which folder is the disc to keep, move the other "
                      "out of this folder, then import it again.")
        elif beets_merge:
            reason = (f"Beets would merge these folders into one album ({names}), but they are not "
                      "plain disc folders, so they may be different albums. Sort it into one folder per "
                      "album, or name the discs CD 1, CD 2, ..., then import it again.")
        elif beets_split:
            reason = (f"These disc folders are not named alike ({names}), so Beets would import each one "
                      "as its own album. Rename them to one pattern (CD 1, CD 2, ...), then import it again.")
        else:
            reason = (f"This folder holds audio in more than one place ({names}{extra}), so it is not "
                      "clear which files form one album. Beets could merge different albums or split "
                      "one album. Sort it into one folder per album, then import it again.")
    return {"action": action, "conflict": conflict, "mixed": bool(conflict), "parts": parts,
            "root_audio_files": loose, "kinds": kinds, "reason": reason,
            "disc_numbers": numbers if verify else {}, "verify": verify}


def classify_unit(root_audio_files: int, subfolders: Mapping[str, int],
                  inner: Mapping[str, Tuple[int, Mapping[str, int]]]) -> Dict[str, object]:
    """``classify_layout`` one level deeper (#894 review): ``inner`` maps each
    subfolder name to its own ``(top-level audio, {its subfolders: audio})``.
    A plain multi-disc set is plain only when every disc folder holds its audio
    directly. Beets merges EVERYTHING below disc folders into one album, so
    ``CD 1/FLAC`` + ``CD 1/MP3`` (two editions), ``CD 1/FLAC`` + ``CD 2/MP3``
    or album folders inside ``CD 1`` would be merged silently: the whole unit
    is refused instead (``mixed_editions``, or ``ambiguous_layout`` when the
    disc folder itself holds several albums)."""
    layout = classify_layout(root_audio_files, subfolders)
    if layout["action"] != "unit" or layout["conflict"]:
        return layout
    nested: List[str] = []
    conflict = ""
    for part in layout["parts"]:
        loose, subs = inner.get(str(part["name"]), (0, {}))
        audio_subs = sorted(n for n, c in subs.items() if int(c or 0) > 0)
        if audio_subs:
            nested += [f"{part['name']}/{n}" for n in audio_subs]
            conflict = conflict or str(classify_layout(loose, subs)["conflict"] or "mixed_editions")
    if not nested:
        return layout
    reason = (f"This folder's disc folders hold further audio folders ({', '.join(nested)}). Beets would "
              "merge everything below the disc folders into one album, which can mix editions or formats "
              "or merge different albums. Keep one edition with its audio directly in each disc folder, "
              "then import it again.")
    return {**layout, "conflict": conflict, "mixed": True, "reason": reason, "nested": nested}
