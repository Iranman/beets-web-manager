# ADR 0008: One canonical artist-folder resolver

Date: 2026-12-27

## Status

Accepted (owner decisions, 2026-12-27). The resolver module exists; the Beets path
field, Clean All consolidation, Lidarr/Plex reconciliation and the catalog cards are
later work that must call it.

## Context

The common Beets template `$albumartist%if{$mb_albumartistid, ($mb_albumartistid),}`
writes the credit text plus the first credited artist's MBID into the artist folder
name. Every distinct credit ("2 Chainz feat. Ludacris", "2 Chainz & Lil Wayne",
composer-first classical credits) creates another folder for the same artist. On
the maintainer's library, 16 MBIDs had 65 folders. Lidarr never creates credit
folders, so the two apps disagree about where an album lives.

## Decision

`backend/canonical_artist.py` is the only code that decides an artist folder name.
Imports, the `$canonical_artist` path field, Clean All, Lidarr/Plex reconciliation and
the catalog all call it. Nothing else builds an artist folder name from tags.

1. Folder = `<current MusicBrainz name for the MBID> (<artist MBID>)`. The MBID in
   the folder name is the authoritative ownership key. Album folders are unchanged:
   `Album (YYYY) {release-group MBID}` (ADR 0002).
2. The owner is the **first credited album artist**. This covers feat./&/x credits,
   genuine collaborations and classical composer-first credits, and it matches Lidarr.
3. The credit text never becomes a folder name. Every unverifiable, ambiguous or
   conflicting case returns `NeedsReview`. There is no silent fallback.
4. Different MBIDs never share a folder, and names are never compared (two
   "Nirvana" artists keep two folders).
5. The resolver decides folder names only. It never touches artist, albumartist or
   featured-artist tags.
6. MusicBrainz is asked through `provider_boundary` only. Verified answers are cached in
   `WEB_MANAGER_DATA_DIR/canonical_artist_names.json`, which adds no Beets table or
   column. A provider failure is never cached and never guessed around.

## Interface contract

Module `backend.canonical_artist` sits in the domain layer: it imports only
`app_runtime`, `json_state` and `provider_boundary`, and never imports Flask.

```python
resolve(mb_albumartistids, albumartist="", *, mb_albumartistid="", folder_mbid="",
        refresh=False, cache=None, replacements=None) -> Resolved | NeedsReview
```

- `mb_albumartistids`: Beets' multi-value field, in credit order, as a list or a
  `\0`/`;`-joined string. Element 0 is the owner.
- `mb_albumartistid`: Beets' single-value field. It is optional. When both fields are
  given, it must equal element 0 of `mb_albumartistids`. When the multi-value field is
  empty, this field alone is used.
- `albumartist`: the credit text. It is used only as review context, never to name a folder.
- `folder_mbid`: the MBID parsed from the folder the album sits in now (Clean All).
  When it is non-empty and different from the album's owner MBID, the result is `NeedsReview`.
- `refresh=True`: asks MusicBrainz again even on a cache hit, to detect a rename.
  A failed refresh returns `NeedsReview`, never the stale name.
- `cache`: an `ArtistNameCache`. The default is the process-wide cache in `WEB_MANAGER_DATA_DIR`.
- `replacements`: a list of `(compiled regex, replacement)` pairs. Pass Beets'
  `lib.replacements` to honour the user's `replace:` config. The default is Beets 2.14.1's
  `config_default.yaml` list (`BEETS_DEFAULT_REPLACEMENTS`).

`Resolved(mbid, canonical_name, folder_name, source)`:

- `mbid`: the lower-case owner MBID.
- `canonical_name`: the current MusicBrainz name, unsanitised, for display.
- `folder_name`: the whole component `"<name> (<mbid>)"`, sanitised the way Beets'
  `util.sanitize_path` sanitises an evaluated template. Sanitising the whole component
  means "R.E.M. (…)" keeps its dot.
- `source`: `"cache"` or `"musicbrainz"`.

`NeedsReview(reason, detail)` has a `retryable` property, which is True only for
provider failures. The reason codes are stable:

| reason | meaning | retryable |
|---|---|---|
| `missing_mbid` | no artist MBID on the album | no |
| `invalid_mbid` | a non-empty MBID field holds something that is not a UUID | no |
| `conflicting_mbids` | `mb_albumartistid` differs from the first `mb_albumartistids` entry | no |
| `folder_mbid_conflict` | the current folder's MBID differs from the album's owner MBID | no |
| `mbid_not_found` | MusicBrainz answered 404/400 for the MBID | no |
| `mbid_redirected` | MusicBrainz merged the MBID into another (`detail.redirected_to`) | no |
| `mb_name_missing` | MusicBrainz answered with no name | no |
| `provider_unavailable` | MusicBrainz was down, timed out, refused or sent a malformed response | yes |
| `provider_rate_limited` | MusicBrainz answered 429 | yes |

Every `detail` carries `albumartist` plus the fields that explain the reason. It
holds no secrets.

Helpers:

- `parse_folder_name(name) -> (display_name, mbid) | None` accepts only a trailing
  `" (<uuid>)"`. The album form `{uuid}` and names without an MBID give `None`.
- `group_folders_by_mbid(names) -> ({mbid: [names]}, [names without MBID])` groups by
  identical MBID only.
- `folder_name(canonical_name, mbid, replacements=None)` and
  `sanitize_component(text, replacements=None)`.
- `lookup_name(mbid, *, refresh=False, cache=None) -> (name, source) | NeedsReview`.

### Obligations on callers

- **Beets path field (`$canonical_artist`, beets-integration).** Return
  `Resolved.folder_name` for the artist component. On `NeedsReview`, do not emit a
  credit-based folder. Refuse or hold the import and route it to Review with the reason code.
- **Clean All consolidation (library-transaction).** Group folders with
  `group_folders_by_mbid`. A folder name's MBID is a claim, so call `resolve(...,
  folder_mbid=<that MBID>)` with the album's own tags before moving it. Move only
  on `Resolved`, and only into `folder_name`. Report every `NeedsReview` as
  unresolved. Folders with no MBID are never grouped by name. Use `refresh=True` once
  per MBID per run so that renames are applied.
- **Catalog (frontend via backend).** Key artist cards by `mbid` and show `canonical_name`.
- **Lidarr/Plex reconciliation (integrations).** Compare paths by MBID, not by name.

## Consequences

- One rule decides artist folder names everywhere, so a second Clean All run or a
  later import cannot recreate a credit folder.
- A MusicBrainz outage stops artist-folder decisions for MBIDs that are not cached yet. They go to
  Review as retryable, and nothing is guessed.
- The older helpers in `library_service` (`_artist_folder_canonical_name`,
  `_artist_folder_mbid_from_name`, `_artist_mbid_from_folder`) and
  `musicbrainz_service._mb_artist_lookup_by_id`, which treats an outage as "no name"
  and falls back to folder text, are superseded. They are replaced when the
  Clean All owner rewires the artist-folder stages onto this module.
