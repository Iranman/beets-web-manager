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

Module `backend.canonical_artist` sits in the domain layer: it imports only the
standard library, `json_state` and `provider_boundary` (which pulls in `security`), and
never imports Flask or `backend.app_runtime`. Importing it has no side effects: no
JobStore, no threads, no app config load. That makes it safe to load inside a native
`beet` process for the `$canonical_artist` path field. A test checks this in a fresh
interpreter. `WEB_MANAGER_DATA_DIR` is read from the environment only when the default
cache is first used, and `RuntimeError` is raised then if it is unset; pass `cache=` to avoid it.

```python
resolve(mb_albumartistids, albumartist="", *, mb_albumartistid="", folder_mbid="",
        refresh=False, cache=None, cache_only=False, replacements=None,
        asciify=False, max_length=200, sep_replace="_",
        drive_sep_replace="_") -> Resolved | NeedsReview
```

- `mb_albumartistids`: Beets' multi-value field, in credit order, as a list or a
  `\0`/`;`-joined string. Element 0 is the owner. Positions are kept as given and
  never compacted, so a blank or `None` entry cannot shift the owner. A blank first
  entry gives `missing_mbid`, even when later entries are valid: the second artist
  never inherits the album. A blank or non-UUID later entry gives `invalid_mbid`.
- `mb_albumartistid`: Beets' single-value field. It is optional. When both fields are
  given, it must equal element 0 of `mb_albumartistids`. This field is used alone only
  when the multi-value field is completely empty (every entry blank); a field with a
  blank first entry and valid later entries is `missing_mbid`, not a fall-through.
- `albumartist`: the credit text. It is used only as review context, never to name a folder.
- `folder_mbid`: the MBID parsed from the folder the album sits in now (Clean All).
  When it is non-empty and different from the album's owner MBID, the result is `NeedsReview`.
- `refresh=True`: asks MusicBrainz again even on a cache hit, to detect a rename.
  A failed refresh returns `NeedsReview`, never the stale name.
- `cache_only=True`: never asks MusicBrainz. A cache miss returns `not_cached`.
  Combining it with `refresh=True` raises `ValueError`.
- `cache`: an `ArtistNameCache`. The default is the process-wide cache in `WEB_MANAGER_DATA_DIR`.
- `replacements`: a list of `(compiled regex, replacement)` pairs. Pass Beets'
  `lib.replacements` to honour the user's `replace:` config. The default is Beets 2.14.1's
  `config_default.yaml` list (`BEETS_DEFAULT_REPLACEMENTS`).
- `asciify`, `max_length`, `sep_replace`: Beets' `asciify_paths`, effective maximum
  filename length and `path_sep_replace`. Defaults are Beets' defaults (`False`, 200 =
  `beets.util.MAX_FILENAME_LENGTH`, `"_"`). These, and `replacements`, are passed to
  `folder_name`.

**Every caller that builds or compares a folder must pass the user's Beets settings**:
`replacements=lib.replacements`, `asciify=bool(config["asciify_paths"])`,
`max_length=beets.util.get_max_filename_length()`,
`sep_replace=config["path_sep_replace"].as_str()`,
`drive_sep_replace=config["drive_sep_replace"].as_str()`. The `$canonical_artist` path field
and Clean All must pass identical values, or they build different folder names and
albums move back and forth.

`Resolved(mbid, canonical_name, folder_name, source)`:

- `mbid`: the lower-case owner MBID.
- `canonical_name`: the current MusicBrainz name, unsanitised, for display.
- `folder_name`: the whole component `"<name> (<mbid>)"`, built exactly as Beets 2.14.1
  builds a directory component of `Item.destination`: `asciify_path` when `asciify`,
  then `util.legalize_path` (sanitise, truncate to `max_length` UTF-8 bytes, re-sanitise,
  and fall back to `beets.util.CHAR_REPLACE` when truncation fights the user's
  replacements). Sanitising the whole component means "R.E.M. (…)" keeps its dot.
  A test compares it with the real `beets.util.legalize_path`.
  Before sanitising, the name is treated as Beets' `for_path` treats a template field
  value: a leading `X:` drive becomes `drive_sep_replace` and separators become
  `sep_replace`. So the result is always one path component, even when the user's
  `replace:` config has no `[\\/]` rule, and Clean All can join it directly. A parity
  test runs real Beets (`Item.evaluate_template(for_path=True)`, `asciify_path`,
  `legalize_path`) with and without that rule. Two deliberate differences from Beets,
  both for safety:
  - slash, backslash and NUL are replaced on every OS, where Beets replaces only
    `os.sep`/`os.altsep`. A literal `\` in an artist name on Linux with no backslash
    rule would therefore differ from Beets' folder;
  - separators are replaced again after sanitising, in case a `replace:` rule adds one.

  `folder_name` raises `ValueError` when `sep_replace` or `drive_sep_replace` contains a
  separator, or when the result would be empty, `.` or `..`. `resolve` turns that
  into `folder_name_too_long`.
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
| `provider_rate_limited` | MusicBrainz answered 429, or 503 with its rate-limit body | yes |
| `not_cached` | `cache_only=True` and the MBID is not in the cache | yes |
| `folder_name_too_long` | truncation to `max_length` cut the `(mbid)` off the folder name, or the result would be empty, `.` or `..` | no |

Every `detail` carries `albumartist` plus the fields that explain the reason. It
holds no secrets.

Helpers:

- `parse_folder_name(name) -> (display_name, mbid) | None` accepts only a trailing
  `" (<uuid>)"`. The album form `{uuid}` and names without an MBID give `None`.
- `group_folders_by_mbid(names) -> ({mbid: [names]}, [names without MBID])` groups by
  identical MBID only.
- `folder_name(canonical_name, mbid, replacements=None, *, asciify=False,
  max_length=200, sep_replace="_", drive_sep_replace="_")` and `sanitize_component(text, replacements=None)`.
- `lookup_name(mbid, *, refresh=False, cache=None, cache_only=False) -> (name, source) | NeedsReview`.

MusicBrainz pacing: the resolver spaces its own requests at least
`MB_MIN_INTERVAL_SECONDS` (1.0) apart per process, so callers need not pace. Cache hits
make no request. Other MusicBrainz callers in the process are not counted against it.

Outbound policy: inside Web Manager, `backend.security.install_secure_urllib()` has
already replaced `urllib.request.urlopen`. In a bare `beet` process nothing installs it,
so `provider_boundary` falls back to the stdlib `urlopen`. The only URL the resolver
fetches is the fixed `https://musicbrainz.org/ws/2/artist/<uuid>`, with the UUID
validated first. A path-field caller that wants the pinned connector, or no network at
all, should call with `cache_only=True`.

### Obligations on callers

- **Beets path field (`$canonical_artist`, beets-integration).** Return
  `Resolved.folder_name` for the artist component. On `NeedsReview`, do not emit a
  credit-based folder. Refuse or hold the import and route it to Review with the reason code.
  Implemented in `beetsplug/webmanager/canonical_path.py`: the field is cache-only and
  raises `CanonicalArtistUnresolved` (a Beets `UserError`) on a miss or `NeedsReview`.
  Misses are resolved once per album before anything is placed: at `import_task_created`
  (as-is) and `import_task_choice` (autotagged), which skip (hold) an unresolved task as
  `canonical_artist_unresolved` so Web Manager queues it for Review, and before the
  move, modify-with-move, relocation, replace-item-file and destination-preview
  operations, which refuse with `CANONICAL_ARTIST_UNRESOLVED`. Every call passes the live
  `replacements`, `asciify_paths`, `path_sep_replace` and maximum filename length.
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
