---
name: Beets Web Manager
description: Self-hosted operator console for a Beets music library, in the warm-dark Record shelf theme.
colors:
  shelf-black: "#171310"
  shelf-walnut: "#201a16"
  shelf-oak: "#2a231d"
  shelf-oak-raised: "#342c25"
  shelf-edge: "#4b4137"
  field-border: "#8f8170"
  label-cream: "#f6f0e7"
  sleeve-muted: "#c4b5a2"
  sleeve-muted-2: "#a39481"
  muted-text: "#ab9d8b"
  brass: "#d39e3f"
  brass-bright: "#e2b25c"
  brass-deep: "#b5822b"
  brass-pale: "#f6dfae"
  brass-ink: "#1a140e"
  brass-patina: "#8f6420"
  focus-brass: "#f0c46a"
  danger: "#991b1b"
  danger-text: "#f87171"
  warning: "#f59e0b"
  success: "#4ade80"
  info: "#60a5fa"
typography:
  wordmark:
    fontFamily: "Iowan Old Style, Palatino Linotype, Palatino, Book Antiqua, Georgia, serif"
    fontSize: "1rem"
    fontWeight: 600
  headline:
    fontFamily: "Iowan Old Style, Palatino Linotype, Palatino, Book Antiqua, Georgia, serif"
    fontSize: "1.5rem"
    fontWeight: 600
    letterSpacing: "0em"
  title:
    fontFamily: "Inter, ui-sans-serif, system-ui, Segoe UI, sans-serif"
    fontSize: "1rem"
    fontWeight: 600
  body:
    fontFamily: "Inter, ui-sans-serif, system-ui, Segoe UI, sans-serif"
    fontSize: "0.875rem"
    fontWeight: 400
    lineHeight: 1.43
  label:
    fontFamily: "Inter, ui-sans-serif, system-ui, Segoe UI, sans-serif"
    fontSize: "0.75rem"
    fontWeight: 600
rounded:
  sm: "4px"
  md: "6px"
  lg: "8px"
  pill: "9999px"
spacing:
  xs: "4px"
  sm: "8px"
  md: "12px"
  lg: "16px"
  xl: "20px"
components:
  button-primary:
    backgroundColor: "{colors.brass}"
    textColor: "{colors.brass-ink}"
    rounded: "{rounded.md}"
    height: "32px"
  button-primary-hover:
    backgroundColor: "{colors.brass-bright}"
  button-secondary:
    backgroundColor: "#241e19"
    textColor: "#f8f1e7"
    rounded: "{rounded.md}"
    height: "32px"
  button-disabled:
    backgroundColor: "{colors.shelf-walnut}"
    textColor: "{colors.sleeve-muted-2}"
  input-field:
    backgroundColor: "{colors.shelf-walnut}"
    textColor: "{colors.label-cream}"
    rounded: "{rounded.md}"
  card:
    backgroundColor: "{colors.shelf-oak}"
    rounded: "{rounded.lg}"
    padding: "16px"
  nav-tab-active:
    backgroundColor: "#2b1e0b"
    textColor: "#faf6f0"
  chip:
    backgroundColor: "{colors.shelf-oak-raised}"
    textColor: "{colors.label-cream}"
    rounded: "{rounded.md}"
---

# Design System: Beets Web Manager

<!-- Recorded by `impeccable document` (scan mode) from frontend/src/styles.css, frontend/src/theme.ts
     and the shipped components. Descriptive language was chosen without an owner interview; the
     owner named the direction "Record shelf" (PRs #676, #678). -->

## Overview

**Creative North Star: "The Record Shelf"**

A late-evening listening room: dark wood shelving, cream sleeve labels, and one warm brass lamp that picks out what needs a hand. The interface is an operator console first. It is dense, tabular and calm, and the record-shop identity lives in a few precise places: the neon sign in the header, the serif page titles, and brass on the one thing the operator should act on next.

Surfaces are warm charcoal and brown-black, never blue-grey. Depth comes from stepping the walnut-to-oak surface ladder and a thin warm border, not from shadows. Brass is scarce on purpose: primary actions, the active tab, focus, and progress.

**Key Characteristics:**
- Warm dark only; there is no light theme.
- One accent (brass), used for action, selection, focus and progress.
- Serif display face for the wordmark and page titles; a system sans for everything an operator reads or clicks.
- Flat, bordered panels with tonal steps instead of elevation.
- Status colour (red, amber, green, blue) is reserved for job and evidence state, always paired with a text label.

## Colors

Warm wood neutrals with a single brass accent and a conventional semantic set for state.

### Primary
- **Brass** (`brass`): primary buttons, active navigation underline, progress bars, links that start the next step.
- **Bright Brass** (`brass-bright`): hover on brass surfaces, focused input labels.
- **Deep Brass** (`brass-deep`): pressed state of primary buttons.
- **Pale Brass** (`brass-pale`): the wordmark.
- **Brass Ink** (`brass-ink`): text on brass fills (at least 4.5:1).
- **Focus Brass** (`focus-brass`): the 2px focus ring on every control.

### Neutral
- **Shelf Black** (`shelf-black`): page background.
- **Walnut** (`shelf-walnut`): header bar, input fields, disabled buttons.
- **Oak** (`shelf-oak`): cards, panels, menus.
- **Raised Oak** (`shelf-oak-raised`): chips, hover rows, progress tracks.
- **Shelf Edge** (`shelf-edge`): panel borders and dividers.
- **Field Border** (`field-border`): input outlines (at least 3:1 against every surface).
- **Label Cream** (`label-cream`): primary text.
- **Sleeve Muted** (`sleeve-muted`, `sleeve-muted-2`, `muted-text`): secondary text, hints and metadata (`muted-text` is the floor: at least 4.5:1 on every surface).

### Semantic
- **Danger** (`danger`, `danger-text`): destructive buttons and failed state.
- **Warning** (`warning`): review-needed and caution state.
- **Success** (`success`): completed and verified state.
- **Info** (`info`): running and informational state.

**The One Lamp Rule.** Brass marks the one thing to do next. If two brass fills sit side by side, one of them is wrong.

**The Label-With-Colour Rule.** State colour never stands alone: every red, amber, green or blue chip carries its word ("Failed", "Running", "2 to review").

## Typography

**Display Font:** Iowan Old Style (with Palatino Linotype, Palatino, Book Antiqua, Georgia)
**Body Font:** Inter (with ui-sans-serif, system-ui, Segoe UI)

**Character:** A bookish serif for names and titles, set against a plain system sans that keeps dense tables readable. No web fonts are downloaded.

### Hierarchy
- **Wordmark** (600, 1rem): "Beets Web Manager" in the header.
- **Headline** (600, 1.5rem): the page title, one per screen.
- **Title** (600, 1rem): section headings inside a page.
- **Body** (400, 0.875rem): descriptions, table cells, messages.
- **Label** (600, 0.75rem): chips, field labels, metadata, timestamps.

**The Serif Is For Names Rule.** The display serif is for the wordmark and page and section titles only, never for buttons, labels, data or numbers.

## Layout

Single column inside a centred container (max 1536px) under a sticky 56px header. Pages stack bordered panels with 16px gaps; panels pad 12 to 16px. Controls sit on an 8px rhythm (gap-2 is the default). At phone width the primary tabs scroll sideways instead of wrapping, panels go full width with 12px side gutters, and nothing scrolls horizontally down to 320px.

## Elevation & Depth

Flat by default. Depth is tonal: Shelf Black, then Walnut, then Oak, then Raised Oak, each separated by a 1px Shelf Edge border. Shadows appear only on floating layers (menus, dialogs, toasts), as a soft black drop.

**The Flat Shelf Rule.** Panels at rest have a border and no shadow.

## Shapes

Gently rounded rectangles: 6px on buttons, inputs and chips, 8px on panels and cards, full pills only for count badges and status dots. The vinyl record mark is the one circular brand form.

## Components

### Buttons
- **Shape:** gently rounded (6px), at least 32px tall, label on one line.
- **Primary:** brass fill, brass-ink label. One per decision.
- **Secondary:** dark walnut fill with a light outline; hover lifts the border to bright brass.
- **Tertiary:** text only; hover adds a faint brass wash.
- **Danger / Warning:** deep red or deep amber fill with light text.
- **Disabled:** recessed walnut fill, soft border, muted label; looks the same in every variant.

### Chips
- **Style:** Raised Oak fill or a tinted outline in the state colour, 6px corners, 0.75rem semibold label.

### Cards / Containers
- **Corner Style:** 8px.
- **Background:** Oak or Walnut on Shelf Black.
- **Shadow Strategy:** none (see Elevation).
- **Border:** 1px Shelf Edge.
- **Internal Padding:** 12 to 16px.

### Inputs / Fields
- **Style:** Walnut fill, Field Border outline, 6px corners, MUI small size.
- **Focus:** outline turns brass; label turns bright brass; the global 2px focus-brass ring shows on keyboard focus.
- **Disabled:** raised oak fill at reduced opacity.

### Navigation
- **Header:** a flat walnut bar closed by a 1px Shelf Edge border. No shadow, blur or gradient hairline: the header follows the Flat Shelf Rule like any panel.
- **Sign bay:** the neon sign (below) sits at the left of the header with no divider or frame; its walnut feathers into the header.
- **Tabs:** text tabs (Library, Import, Jobs) with a 2px brass underline and a faint brass wash when active.
- **System menu:** a full-height header button, a gear plus the word "System" (the word from `md` up). It holds Settings and Diagnostics (the System page at `/system`), then a divider and the app-level pair, Restart app (danger text) and Sign Out. On a page the menu holds (Settings, Diagnostics), the button wears the active-tab treatment (brass wash and the same 2px brass underline on the header edge), so every screen has a "you are here" cue.
- **Job status:** the Jobs tab carries separate pills for running (Info blue, matching the Jobs page) and failed (red) counts, both shown when both apply; each pill names its count for assistive technology and as a tooltip. Beside the System button, a status line spells the counts out ("2 running", "1 failed") from `lg` up; below that the 72px sign takes the room and the Jobs tab pills carry the counts. Colour is never the only signal.

### Page frame
- One centred container (max 1536px), 12px gutters on phones and 16px from `sm`.
- **The One Title Rule:** each screen's single `h1` inside `main` is the display serif. The frame sets it in `styles.css`, so a view only chooses size and colour.

### Owner artwork only (permanent rule)
- The owner's supplied artwork (the neon sign, the wood textures, the crates, dividers, shelf, sleeve paper, placeholders and backgrounds under `frontend/public/assets/record-store/`) is **approved production artwork, not a reference to recreate**. Use the actual files.
- **Allowed:** non-destructive crop, uniform resize, positioning, seamless re-cut for tiling, and web optimisation (format and quality). **Never:** recolour, re-texture, a brightness, saturation, glow or colour filter, a gain, a blend, a wash or vignette painted over the art, a non-uniform stretch (`100% 100%`, `border-image … stretch`), or a CSS, SVG or generated stand-in for a supplied asset.
- Every shipped file is listed in that folder's README with its sha256, its supplied source's sha256 and its derivation; `tests/RecordStoreAssets.test.tsx` checks the table and `tests/RecordStoreAssetRule.test.tsx` fails on any filter (other than a depth `drop-shadow`), blend, mask, gradient, generated texture, soft inset light, dimming or stretch on a rule that paints owner art. The two documented exceptions: the neon's feathered mask and `lighten` blend in the header (interim until the owner's transparent neon arrives, REQ-4), and an empty crate receding at 50% opacity (a state cue).
- **A missing or unsuitable asset is asked of the owner, never improvised.** The owner approves new artwork in the design workspace and exports it to the git-ignored `docs/design/approved/`, with a note naming what each file replaces; integrate exactly those files and verify them by sha256. Pending today: a dark-stained maple crate (REQ-1) and a dark shelf (REQ-2) to replace the interim honey `alphabet-crate.webp` and `walnut-shelf.webp`, and the transparent neon (REQ-4).
- **Light** comes from three purposeful CSS lamps only: a small pool over each Recently added cover, one over an open crate, one on the Cover Flow wall. Each is plain transparent light (an alpha colour on a blurred shape, no blend mode) placed behind the art on empty room, never painted onto the art. The room, the A–Z crate grid and the operational panels carry no light of their own.
- Elements that are not owner art (the playlist mixtape J-cards and their paper tooth, the record ring, the album art itself) are outside this rule.

### Neon sign (signature)
- The owner-approved sign artwork, cropped and downscaled (never repainted) from the owner's reference neon, in `frontend/public/assets/record-store/` (provenance and sha256 in its README): `neon-sign.webp` (1086×362) from `sm` up, `neon-icon.webp` (the record, 256×256) on a phone, swapped by a `<picture>` in `components/layout/NeonSign.tsx`. A red outlined BEETS, golden-ivory WEB MANAGER and the amber record with partial grooves, lit against walnut.
- **Header height:** `--bw-header-h` is 56px on a phone and 72px from `sm` up. Everything sticky under the header reads the token. From `sm` up the sign fills a 245×72 box with `object-fit: cover`: its proportions are kept (never stretched), it reads about 13% larger and loses a little walnut top and bottom. Its ends fade into the header over 9% each side and its top and foot over 10–15%, so the walnut never reads as a plate. On a phone the record is 40px (so every tab fits at 320px) and its right edge, which cuts a red glow off, is feathered. The lettering is never dimmed, and there is no frame, border or hardware.
- One accessible name for the whole sign, "Beets Web Manager" (`role="img"`); the image itself has empty alt text.
- The sign's ends feather (a mask) and its own baked walnut lightens into the header boards (`mix-blend-mode: lighten`). This is the one interim exception to the owner-artwork rule and goes when the owner's transparent neon (REQ-4) lands.
- **Login and first-run** show the same `neon-sign.webp` as their brand (plain, unmasked, at its 3:1, `.login-sign`); on Login the image's alt text names the page's one `h1`.
- **No tonearm.** The sign is the approved logo and does not change while jobs run; the Jobs tab pills and the "N running" status line carry job state. (The Jobs page's Platter keeps its own tonearm.)

### Now Working bar (shell signature)
- A persistent, compact station docked at the foot of the shell (`components/NowWorkingBar.tsx`) showing the one running job. It is **presentational over job state the frontend already holds** — the shared `['jobs']` query via `useGlobalJobs` — so it adds no endpoint and never starts, cancels or changes a job.
- **Idle it renders nothing** (no footprint, never covers content, never steals focus). While a job runs it shows: a spinning record ring (the one app-wide use of the ring's spin, motion-gated), the album cover as a sleeve (`SleeveArt` from the existing art endpoints, a static record ring when there is none), the job title, the current step as a `.liner-label` with its progress text, and a **determinate brass progress bar** (`.nowbar-progress`, the polished-brass fill from `progress_percent`; an indeterminate brass sweep only when no percent is reported, reduced-motion falls back to a static half-lit track). The percent is also printed in words.
- **Expandable, not required.** A Details toggle reveals the last few live log lines (from `job.log`, already in the payload, cleaned through the shared `jobFeed` helpers); when no lines are present yet it links to Jobs & Cleanup instead. A **Jobs** link is always present. It is collapsed by default and dismissible.
- **Completion is quiet and never motion/colour alone.** When the running job finishes, the ring closes to a brass check (or an alert for a failure) beside a state word — "Completed" or "Finished with errors" — in a polite `role="status"` region, so assistive tech is told. It clears itself after a few seconds.
- **Solid walnut, no glass:** the bar sits over page content (including tables), so it uses a solid `walnut-900` surface — there is no glass behind the Library either. Brass-on-walnut and text stay WCAG AA; controls keep a 44px hit target on coarse pointers; no horizontal overflow at 320/390/1440.

### Crate materials (Library; reusable on other pages)
- **Walnut wood** is the owner's `walnut-grain.webp` (`--rs-wood`) at its own exposure: the List-view crate (`.crate`, scaled uniformly to at least its width and repeated downwards only, since the file is not seamless across), the A–Z tabs and view toggles (`.crate-tab`), the letter-divider boards, and the open crate's rails and lip. Tokens: `walnut-950` (bottom board), `walnut-900` (crate floor), `walnut-800` (row hover), `walnut-700` (rules on wood). Text on wood is `zinc-100`/`zinc-300`; check any smaller or muted text against the grain's lightest tenth.
- **Crate dividers** (`.crate-tab`) are walnut-grain tabs; the selected tab gets a 2px brass top edge and `aria-pressed`. The List view's letter dividers (`.crate-divider`) are cut from the owner's `artist-divider.webp` (cover-cropped, never stretched) with the letter in the crate ink. Below `sm` (640px) the A to Z tabs are one row that scrolls sideways, so the crate stays above the fold on a phone; from `sm` up they wrap.
- **Paper:** the kit's `sleeve-paper.webp` on the back cover and the placeholder kit's own jackets. No generated grain is laid over any sleeve or placeholder.
- **Operational panels** (Workbench, Jobs, Submissions, Library Changes, System, Settings, Playlists, sign-in) are plain near-black (`--ops-wood`, `walnut-900`, `--bw-surface`) with a hairline edge: no generated grain, no sheen, no brass wash.
- **Sleeves have depth** (`.sleeve`): two offset edges of the sleeves behind and a soft drop. This is the one exception to the Flat Shelf Rule, because a sleeve is an object, not a panel.

### Imagery
- Album and artist art lead: cover tiles, a header shelf of leaning sleeves, and a blurred, tinted cover backdrop (`.lib-backdrop`) behind the artist header, bleeding to the content frame.
- Art comes only from the existing endpoints (`/api/albums/<id>/art`, `/api/disk-art`, artist image URL) with their fallbacks. No stock photos, no hotlinked images.
- No art: the authored sleeve placeholder (an SVG record half out of its sleeve) or, for artists, initials on a record label ringed by SVG grooves (`.lib-groove`, `.lib-label`).
- Every image is lazy, sits in a box of fixed size (no layout shift) and has alt text; decorative copies (the shelf, backdrops, the flip's front face) use `alt=""` and are hidden from assistive technology.

### Library signature: the sleeve flip
- Clicking (or Enter on) the centred album's sleeve turns it over in place (`.cf-flip-card`, `.flip-inner`, `.flip-face`): 620ms, `cubic-bezier(0.16, 1, 0.3, 1)`, transform only, `rotateY(180deg)` with `backface-visibility: hidden`. Flip to cover, Escape or a click on the shelf turns it back (`.is-closing`, `sleeve-unflip`, 620ms ease-in). There is no dialog any more: a Grid tile opens its album in Cover Flow, already turned over (below).
- The back cover (`.flip-back`) is the kit's `sleeve-paper.webp` inset in a plain dark jacket edge (a flat colour). It is printed in brown ink: `--sleeve-ink #2b2118`, `--sleeve-ink-soft #5b4733`, `--sleeve-ink-mark #8a2c1d`, all at least 4.5:1 on the paper including the darker corners. Type: the display serif for the album title; a condensed sans (`--sleeve-font`) for the print; a mono (`--sleeve-mono`) for track numbers and times.
- Every album gets the same back: the album's art is never blurred, darkened or tinted behind the print.
- The tracklist is printed with no invented vinyl sides: one disc runs in two unlabelled columns (first half, second half); a release Beets holds as several discs gets one run per disc headed "Disc N", numbered as Beets numbers them. Each row: number, title, length right-aligned. Two columns when the sleeve is at least 28rem wide (a container query), one column below. Long lists scroll inside the paper area (`.sleeve-body`, focusable, named "Tracklist"); the sleeve keeps its square.
- The small print along the foot: artist, title, year, track count, total time and a catalogue number made from the release group ID (omitted when there is none).
- **Listening on the back cover.** Each track row starts with a play/pause control printed in the sleeve ink (`.sleeve-play`): a 24px outlined disc with a drawn play triangle, printed solid with pause bars while that track plays, and a small turning arc while it loads (the arc turns only under `prefers-reduced-motion: no-preference`). On touch the button around the disc is 44px wide and 36px tall. One native `<audio>` element per open sleeve (`preload="none"`) streams `GET /api/items/<id>/audio`, which passes Range on so the browser can seek, and only one track plays at a time. A missing file prints the disc dashed in the mark ink and disabled, and its accessible name says the file is missing on disk. Rows Beets holds no file for (not imported, expected) get no control. A line between the title rule and the tracklist (`.sleeve-now`, reserved so the rows never move) says what is playing, loading or paused, or why a track could not play, in the mark ink. Closing the sleeve or opening another stops the music. On the back cover the global focus ring is printed in the sleeve ink (`--bw-focus: var(--sleeve-ink)` on `.flip-back`), because brass on this paper is about 1:1. This is a listening affordance, not an action on records: it changes nothing in the library. The Review Queue's track comparison reuses the same control (`.review-listen` sets the sleeve tokens to brass ink on the graphite card) on each row that has a downloaded file, streamed by `GET /api/import-review/pending-audio`; only one track plays on the page, even with several players open.
- **In Cover Flow the flip happens in place.** The centred sleeve turns over where it stands on the shelf (`.cf-flip` over the stage, `flipGeometry()` in `CoverFlow.tsx` sizes the back to read on a phone, about 354px on desktop and 270px at 390px): the neighbours, the position and the URL do not change, and there is no dialog. **Flip to cover**, Escape or Backspace on the shelf, a click on the empty shelf, or a click on the centred sleeve lay it face up again; moving the flow (arrows, a side sleeve, the scrubber) lays it face up at once and then moves. **The Grid opens the same flip:** a Grid tile switches to Cover Flow with that album centred and turned over (`?from=grid`, its own history entry; the Grid stays the remembered view). "← Back to Grid", browser Back, the Grid tab, or Escape on the face-up shelf return to the Grid with its page and grid scroll, search, scope and sort as they were. `SleeveBack` is the one back cover; the old dialog wrapper is gone.
- Focus moves to the back cover's title on open and returns to the sleeve on close. The front face is `inert` and `aria-hidden`. Under `prefers-reduced-motion` there is no rotation: the back crossfades in and out (180ms).
- The sleeve flip and the Cover Flow slide (below) are the Library's two authored motions, both started by the user. Nothing animates on load or at rest.

### Library Cover Flow (albums only, default album view)
Cover Flow is an album-level view: when an artist is open, the Cover Flow / Grid toggle picks how that artist's albums are laid out, and Cover Flow is the default. There is no artist Cover Flow; the artist level is the record store crates or the List (below).
- `CoverFlow` (`frontend/src/components/CoverFlow.tsx`, `.cf-*` in `styles.css`) follows the react-coverflow interaction model. The stage is split into slots one sleeve wide; the active sleeve is flat and enlarged (scale 1.5) with its title on a walnut band along its foot; side sleeves sit a slot apart, turned 40deg about Y, smaller and further back. They slide with `transform 600ms ease`. Sleeves stand on the shelf (`transform-origin` at the bottom), and their reflections fade into the stage. The shelf (`.cf-floor`) is a thin walnut plank under the sleeves, lit along its top edge.
- Visible side sleeves: 1 below 480px, 2 below 900px, 3 above. Two more on each side are rendered transparent so they can slide in, and nothing else is in the DOM.
- Navigation: arrows, Home, End and Enter on the focused region (`role="region"`, `aria-roledescription="carousel"`); the wheel or trackpad; drag or swipe (`touch-action: pan-y` keeps vertical page scrolling); a click on a side sleeve; the arrow buttons; the brass scrubber. Each sleeve is named "Album X by Y, 3 of 120", and a polite live region repeats the centred one.
- Reduced motion: a flat strip with no rotation and no transition.
- Going back: a brass "← All artists" (or "← Crate X" when the artist was opened from a crate) text link (`.cf-back`) at the right of the Albums heading; Escape or Backspace on the focused album flow (when the sleeve is turned over, Escape only turns it back); browser or swipe Back, because the open artist is in the URL (`?artist=`). Each lands on the artist grid, and focus follows an in-page drill-in or back. In Cover Flow the artist header is a compact row.
- The Cover Flow / Grid toggle (crate tabs with `aria-pressed`) shows only when an artist is open, at the end of the search row (inside an artist the page title is read by screen readers only, so the shelf sits high); the choice is remembered in `localStorage` under `library.view` and drives the album view. At the artist level the same tabs read Crates / List (`library.browse`).
- The Library is browse-only, a simple overview: counts, search, scope, sort, A to Z and the artist/album navigation. No fix links or buttons to Import, Jobs or Missing IDs, no review pills, badges, stamps or notes. The background disk check polls silently; there is no status line for it. The one issue marker anywhere on the page is a missing track on the back cover: struck through in the soft ink with a small "missing" mark (`.is-missing`, `.sleeve-track-note`). A file in the album folder that Beets does not track says "Not in Beets" in the same small note (no play control, no length); track numbers are Beets' own, and a row Beets numbers 0 prints none. The one exception to "no links out" is the genuinely-empty-library state (below), where the empty shelf points to Import as onboarding, not as an action on records.

### Record store Library (artist level, default)
The Library opens like a record store: what came in lately on the wall, then the bins. The physical materials are the owner's production kit in `frontend/public/assets/record-store/` (nine WebP files, 422 KB in all, each as supplied or cropped, resized or re-cut only; provenance, sizes and sha256 in its README, checked by `tests/RecordStoreAssets.test.tsx`; see "Owner artwork only"). One URL per asset (`--rs-*` in `styles.css`). Every letter, name, count and control is live HTML laid over them; the images are CSS backgrounds and carry no meaning. The full reference mockups stay local and never ship.
- **Page head:** the "Browse music library" title over one quiet line of counts, the Crates / List switch at its right. Search leads the next row; Scope and Sort sit beside it from `sm` up and fold behind a **Filters** button on a phone.
- **Recently added** (`RecentWall`): one row of real covers standing on `walnut-shelf.webp`, newest first, from Beets' own `added` order (`GET /api/albums?q=added-&limit=24`, the first 12 that the Library tree holds; a collaboration card yields to its owning artist's album). A small pool of warm light hangs over each cover (a blurred shape, not a radial gradient), and each casts a contact shadow on the ledge. Each cover is a button named "Title by Artist"; the caption shows on hover and focus, and always on touch. A click opens that artist's Cover Flow centred on the album. Missing art is the usual sleeve placeholder. If Beets cannot be read for it, the wall is left out and the crates stay.
- **Crates** (`CrateHome`): # then A to Z, 7 across from `lg`, 5 from `sm`, 3 on a phone. Each is `alphabet-crate.webp` (a walnut bin of sleeves with a blank divider card) with the letter printed on the card and "N artists" on the front plank. Initials fold accents (É files under E); digits and symbols file under #. An empty letter is disabled, dimmed, and says "no artists".
- **An open crate** (`CrateArtists`, `?letter=X`) has its own compact head in place of the library title, counts and search row (the page h1 stays, for screen readers): a "Library › X" breadcrumb, "Artists — X" with the count, a "Filter artists in X" field (artist names in that crate only; its own state, cleared when the crate closes, never the library search) and "← All crates". The heading takes focus when the crate opens. Then a printed letter strip between two rules (switching letters replaces the history entry, so Back still returns to the crates), then the artists split across two walnut bins (one on a phone) with `walnut-grain.webp` rails and front lip. Each artist is an `artist-divider.webp` card (`ArtistDividerCard`), overlapping the one behind it: the name, which wraps, then real album and track counts. A card is as tall as its content; the next card overlaps a fixed 2.25rem band inside its 2.5rem bottom padding, so no name or count is ever covered. The hover lift is for hover-capable pointers only. No album art, so a crate of hundreds of artists loads two small images. The card takes plain name and counts, ready for MBID-keyed artists later.
- **Cover Flow** stands on the same `walnut-shelf.webp` in front of a dark wall lit from above; no grain streaks across the wall and no mirror reflections. The artist header is one compact row with no blurred-cover band.
- **The back cover** is `sleeve-paper.webp` inset in a dark jacket edge, printed in brown ink on every album; track rows are ruled, and the silent now-playing line takes no room. Turned over, the sleeve is 3.1 slots wide (about 527px on a desktop), at least 320px, and no taller than the room from the stage top to the job tray (or the window foot) less 100px for the caption and scrubber, measured on each turn and on resize, so all three stay in view; on a stage under 480px it spans the stage less 12px a side and the arrows step aside until it is laid face up. The stage grows over the same 620ms as the lift, so the caption glides down. One column of tracks under 36rem of paper; titles and the artist wrap (the title to three lines). On a small back, Flip to cover is a ↺ icon button still named "Flip to cover".
- **Crates / List** at the artist level is remembered (`library.browse`); List is the artist grid. A search from the crates lists its matches straight away.
- Deep links, Back, Forward and refresh work at every level: `?letter=`, `?artist=` and both together.

### Bolder Shelf: deeper walnut + bolder brass (foundation + Library preview)
A bold evolution inside the Record shelf world, through an Operate-tool filter: scanability and speed outrank expression, so motion stays short and reduced-motion-aware and glass is one measured moment. The foundation tokens are shared (reusable by every later view); the application below is on the Library view only for now.

**Brass, with a defined role.** Brass is reserved for exactly three jobs: the primary action, the active/selected state, and live progress. It gets real area — the primary MUI button is a solid brass fill with brass-ink text and a *polished* top-to-bottom sheen (`--bw-accent-polish`, a light-catching gradient); the LinearProgress bar is a polished brass fill; the active crate tab and the centred Cover Flow sleeve wear a brass edge; the selected row gets a brass left rail (`.brass-rail`). A deeper **patina** tone (`--bw-patina #8f6420`, in the frontmatter as `brass-patina`) edges the record ring and quiet brass work. Everything else stays warm neutral so brass reads as signal. Brass-on-walnut and text contrast stay WCAG AA; body text never sits on brass.

**Display serif for big counters too.** This direction extends the serif's reach from the wordmark/titles/names to the oversized liner-note counts (the stat band below). Body text, tables and dense data stay in the clean sans with tabular numerals; metadata gets a letterspaced small-caps label (`.liner-label`, used for format/bitrate/MBID). The display face is still the system serif stack (Iowan Old Style → Georgia): no web font is downloaded, so the no-download rule and the CSP are unchanged. (A downloadable display face is a possible later step, out of scope for this preview.)

**A plain dark room.** The app background (`body`) is the flat near-black `--bw-bg`: no generated grain, no light and no vignette of its own (see "Owner artwork only"). Panels and the crate sit on top as slightly lighter, hairline-edged surfaces; tables stay on a flat panel colour, never directly on texture.

**The private record archive.** The room stays near black. Behind the app is one fixed, decorative layer (`.archive-room::before`, `private-record-archive-background.webp`, sized to the viewport height): recessed walnut cabinets of record spines at the outer edges and, on Library pages only, very faint shelved records behind the content. It reserves no width, never scrolls and never overflows. It is shown at full strength where the viewport leaves margin beside the content (100rem, 1600px, and wider) and not at all below that: never dimmed. Outside the Library a near-black band covers the middle, so Workbench, Jobs, System, Settings and dialogs keep plain operational surfaces. The header is the only floorboard surface (`.shop-fascia`, `header-walnut-floorboards.webp`): the owner's dark espresso planks at their supplied exposure (re-cut only so they tile), with visible seams and staggered butt joints; no wash, the sign's own glow is the only light on them. `walnut-grain.webp` stays for rails and lips, never the header. Genuine covers and placeholder jackets are shown as they are, with nothing printed over them. The # and A–Z crates stand as physical bins with a 3px seam.

**The record ring (signature mark).** `components/RecordRing.tsx` is one vinyl centre-hole ring — patina body, brass centre label, one bright glint — reused as the empty-shelf mark, the loading spinner and the selected dot. Always decorative (hidden from assistive tech, per #612); `spinning` turns it only under `prefers-reduced-motion: no-preference`.

**Motion tokens.** One small set in `:root`: `--dur-hover: 120ms`, `--dur-press: 90ms`, `--dur-lift: 180ms`, `--ease-out`. Nothing on a frequent action exceeds `--dur-lift`, and the global reduced-motion rule caps every transition; the lift and the shimmer are motion-gated.

**Library application:**
- **Library summary line (`.lib-liner`):** the page title in the display serif over one compact line of counts ("205 artists · 474 albums · 2,909 tracks", each count still one text node, the dots drawn by CSS) and the browse-list scope. Plain type on the page, no card and no glass. Unknown counts read "— artists"; folder-tree counts are marked ≈ with the reason and Retry. No diagnostics (catalog version, payload mode) on the browsing page.
- **Album art as hero (`.lib-sleeve`, Library-scoped so Playlists' `.sleeve` is untouched):** larger covers on wider screens (phone grid stays two-up at 8rem), an inner edge highlight and a spine strip down the left, and on hover/focus a 4px lift (motion-gated) with a soft shadow and a 2px brass edge.
- **Designed placeholder:** the no-art sleeve keeps the album's initial in the display serif (`.lib-sleeve-initial`), beside the authored record-in-sleeve SVG; it keeps its "No cover art" accessible name.
- **Loading skeletons (`.lib-skeleton-*`):** cover squares and text lines under a slow, low-contrast warm shimmer (motion-gated), with a polite "Loading library…" status for assistive tech.
- **Character empty state (`.lib-empty`):** shown only when the library is genuinely empty — the record ring, "Nothing on this shelf yet…" in the serif, and a polished-brass "Go to Import" link as the one way in.
### Ops pages: Jobs & Cleanup, Workbench, Submissions (the `ops-*` block in `styles.css`)
- **One record shop, three counters.** Jobs & Cleanup is the listening station, Workbench (Import) the new-arrivals bin, Submissions the checking counter. Each page has one wooden surface, its focal object, and everything else sits in open composition: rules, spacing, an asymmetric split (`.ops-split`, a 15rem heading column beside the work from 64rem). No panel inside a panel, no stat tiles: counts are a `.ops-figures` row on a rule, label over value.
- **The Platter Rule (Jobs).** The running job sits on a record (`Platter` in `views/Jobs.tsx`): the album's cover is the centre label, a brass ring around the platter shows progress, and the tonearm is down while it plays. Its cover comes from the existing art endpoints only (a cached `cover_art_url` the API reports, `/api/albums/<id>/art`, `/api/disk-art`, via `albumArtSources`; never a guessed `/api/release-art-cache/<rgid>`); with no art the label is plain brass. Idle, loading and error keep the empty platter with the arm lifted, so the station never collapses.
- **The one motion moment.** The record turns (5.4s a turn) only while its job is running, only under `prefers-reduced-motion: no-preference`, and pauses while the pointer or focus is on the station. Status text carries the meaning; the spin is decoration.
- **Sleeves** (`components/SleeveArt.tsx`): a fixed-size square, lazy-loaded with width and height set, falling through each art URL and then to an authored blank sleeve (sleeve paper with a record half out). Decorative (`alt=""`) because the album name is always printed beside it.
- **Panels on ops pages.** `.ops-station`, `.ops-bin` and `.ops-counter` are plain `--ops-wood` (#20150e), near-black, with a hairline edge: no generated grain or sheen. Text on it: `zinc-50` 16.6:1, `muted` 6.75:1.
- **The bin (Workbench).** The page is the new-arrivals bin (`.ops-bin`): one walnut surface holding the latest six imports as sleeves (`.ops-arrivals`, from the server's recent-imports record, so only albums that entered the library, names printed beside them; covers from the library album's art endpoint, which falls back to the cached release-group art, and a blank sleeve when neither has art; one sideways-scrolling row below 40rem so the dividers stay near the top on a phone) with the seven sections standing in front as divider cards (`.ops-dividers`, the Headless UI tab list). The selected divider is pulled up out of the bin, the page's one motion moment, still under reduced motion. Below the bin the sections sit in open composition; Recently Imported is a ledger on rules with the album title in the display serif: rows grouped under `.liner-label` calendar-day headings, a 48px sleeve per row (same endpoints and blank-sleeve fallback as the bin), the time of day on the row, and 25 rows at a time behind a "Show more" button.
- **The counter (Submissions).** The release being checked lies on one walnut surface (`.ops-counter`): its sleeve (the target's cover, then the cached release-group cover the queue reports, then the library album's art, then the blank sleeve), the title in the display serif, and what will be submitted. Picking another release sets its sleeve down on the counter (the page's one motion moment, still under reduced motion). The steps are the `.ops-pipeline` numbered rule with `aria-current="step"`; the queue is a ledger of sleeves on rules with text filters; every other section is open on a rule.
- **Controls** in ops pages are at least 40px tall, 44px on coarse pointers; filters are text with a brass underline when on (`.ops-filter.is-on`, `aria-pressed`).
- **Bolder Jobs & Cleanup (`.jobs-bolder`, an appended scoped block in `styles.css`).** The listening station is raised into the Bolder Shelf world, scoped to `.jobs-bolder` so the shared `ops-*` surfaces Workbench and Submissions also use stay untouched. It reuses only what the foundation shipped: brass in its defined role — the live progress ring in polished brass (`--bw-accent-hover`) over an aged-patina track (`--bw-patina`), the playing Clean All phase as a filled brass track number, and the selected history row on the shared `.brass-rail`; the walnut room light with a hairline brass edge on the station; the figure labels as `.liner-label` small-caps over sans tabular values; the Clean All completion as the one oversized display-serif count; and the shared `RecordRing` as the station's loading spinner. The one measured frosted-glass moment is the job-details backdrop (`.jobs-modal-glass`) — an overlay, never behind the feed or the ledgers — with an `@supports` guard and a near-opaque walnut fallback. Behaviour is unchanged: every handler, confirmation (the Clean All checkpoint-discard `confirm`, cancel-job, clear-done), API call and test id is the same, and the record still turns only while a job runs, paused on hover/focus and under reduced motion. No horizontal overflow at 320/390/1440.
- **Bolder Library Changes (`.changes-bolder`, an appended scoped block in `styles.css`).** The audit ledger is raised into the Bolder Shelf world, scoped to `.changes-bolder` so the shared `ops-*` surfaces (the Workbench bin above it, Submissions) stay untouched. It reuses only what the foundation shipped: brass in its defined role — the selected transaction panel and the selected ledger row both on the shared `.brass-rail`, and the one Approve action as the foundation's polished-brass contained button (`theme.ts`, unchanged); the plain near-black panel (`--ops-wood`) with a hairline brass edge on the **one focal object only** — the selected transaction, read as the record pulled from the shelf (`.changes-record`); the figure heads (Date, Job, Dry run, Undo, the confidences) as `.liner-label` small-caps over sans tabular values; the section heading at full display-serif strength; and the shared `RecordRing` as the loading spinner (replacing the two `LinearProgress` bars). Scanability first, so the ledger rows and the metadata/filesystem diffs stay open composition on rules — walnut never sits behind that data. There is **no new frosted-glass moment**: the typed `DELETE ALBUM FILES` dialog and the rollback `confirm` keep their own scrims, unchanged. Behaviour is unchanged: approve/apply/cancel/rollback, the server-owned cancel and rollback eligibility and their reasons, the Markdown/JSON/CSV exports, the status words and their colours, the diff rows, every confirmation, API call and test id is the same. No horizontal overflow at 320/390/1440.
- **Bolder Submissions (`.submissions-bolder`, an appended scoped block in `styles.css`).** The checking counter is raised into the Bolder Shelf world, scoped to `.submissions-bolder` so the shared `ops-*` surfaces Workbench also uses stay untouched. It reuses only what the foundation shipped: brass in its defined role — the current submission step as a filled brass track number on the `.ops-pipeline` rule (with `aria-current="step"` carrying the meaning), the selected review-queue row on the shared `.brass-rail`, and the primary action as the foundation's polished-brass contained button (`theme.ts`, unchanged); the warm walnut room light with a hairline brass edge on the `.ops-counter`; the release being checked shown large with the record-sleeve treatment on `.ops-counter-sleeve` (inner edge highlight, a left spine, a `--bw-patina` edge), its set-down still the ops base's one motion moment; the page title and section headings at full display-serif strength; the Known / Needs review / Optional metadata heads as `.liner-label` small-caps; and the shared `RecordRing` as the loading/resolving spinner. There is no new frosted-glass moment: the one docked surface, the sticky submission action bar (`.submissions-bar`), is solid warm walnut — the same rule the Now Working bar (`.nowbar`) follows — so its text clears AA over any content scrolling behind it, and glass never sits behind the Known/Needs/Optional lists on the counter. Behaviour is unchanged: the MusicBrainz/AcoustID flow, the Review Queue, the "Submit Metadata" selection, mbsubmit, the step tracker, every confirmation, API call and test id is the same. No horizontal overflow at 320/390/1440.
- **Bolder Settings (`.settings-bolder`, an appended scoped block in `styles.css`).** The one editing page (`views/Config.tsx`, `features/plugins/PluginsPanel.tsx`) is raised into the Bolder Shelf world, scoped to `.settings-bolder` so the shared `ops-*` surfaces Workbench, Jobs and Submissions also use stay untouched. It reuses only what the foundation shipped: brass in its defined role — the Save (primary) action as the foundation's polished-brass contained button (`theme.ts`, unchanged), the `LinearProgress` figures bar as the polished-brass live-progress fill, and the sticky section index's left rule as a faint brass rail from 64rem; the warm walnut room light with a hairline brass edge on the one wooden surface (the preferred-format order `.crate`, rank still pale brass); the page title and section headings at full display-serif strength; the sub-group headings and field captions (`Preferred formats`, `Audio layouts`, `Custom max channel count`, `Rejected downloads`, `Plugin Controls`, …) as `.liner-label` small-caps; and the shared `RecordRing` as the refresh/loading spinner on the masthead. There is no new frosted-glass moment — Settings is a form page, so glass never sits behind a field or a secret. Behaviour is unchanged: every setting and its save flow, validation, the revision-conflict handling, the `/config#section` deep-link scroll, the section index/nav, secret masking and reveal (secrets stay masked by default), every confirmation, API call and test id is the same. No horizontal overflow at 320/390/1440.

- **Bolder Workbench (`.workbench-bolder`, an appended scoped block in `styles.css`).** The new-arrivals bin is raised into the Bolder Shelf world, scoped to `.workbench-bolder` so the shared `ops-*` surfaces Jobs and Submissions also use stay untouched. It reuses only what the foundation shipped: brass in its defined role — the selected section divider standing proud of the bin wears the bolder-brass active edge (its pull-up stays the ops base's one motion moment, still under reduced motion) with its count in brass, and the selected row of the Library Changes audit ledger rides the shared `.brass-rail`; the warm walnut room light with a hairline brass edge on the bin (`.ops-bin`), the page's one wooden surface; the latest imports leaning in the bin shown with the record-sleeve treatment on `.ops-arrivals .ops-sleeve` (inner edge highlight, a left spine, a `--bw-patina` edge); the page title ("Workbench") and section headings ("New arrivals", "Recently imported", "Missing MusicBrainz IDs", "Library Changes") at full display-serif strength; and the shared `RecordRing` as the arrivals-loading spinner. There is no new frosted-glass moment: the Workbench has no docked bar or overlay of its own, so glass stays the Library liner's one moment (the Library Changes typed-delete dialog keeps its own identity), and the foundation's polished-brass contained button and `LinearProgress` are left untouched. Behaviour is unchanged: the Import Source selector, Find Music, Review Queue, Recently Imported, Missing IDs, Library Changes and the Playlists tab (moved here in #712, the one playlist home since the consolidation), Run/Resume Pipeline, the download/import actions, every confirmation, API call, deep-link tab (`?tab=…`) and test id is the same. No horizontal overflow at 320/390/1440.

### Playlists: mixtapes (Workbench > Playlists)
- Workbench > Playlists (`/import?tab=playlists`) is the one place for playlist work: making and importing, matching, downloading and importing what is missing, pipeline runs and resumes, review-row repair, and Plex sync. There is no Playlists nav entry; `/playlists[?playlist=]` and `/jobs?tab=playlist-repair[&playlist=]` redirect to the tab (`&view=repair` opens the review-row drawer).
- It uses the Workbench `ops-split` frame. The aside holds the title and the Sync to Plex band (status line, last-sync link, a link to System for the auto-sync settings, Sync All to Plex). The main column shows the saved playlists in the walnut crate, one J-card per playlist; `?playlist=<name>` swaps it for that open playlist (sleeve, figures, the sticky pipeline bar, the job log and the six track-state tabs, with the review-row drawer under Failed/Review). "Add or import playlist" is collapsed under the list: Preview Matches first, then Save Playlist or Save & Download Missing.
- The panel stays mounted while another Workbench tab is shown, so a half-filled form and a followed job survive a tab switch; leaving the tab remembers the open playlist and returns to it.
- The J-card (`.mixtape`) is authored CSS: sleeve paper (`--color-brass-200` with the paper grain), two strips of tape colour across the top third, and the name lettered in the display serif (initials at row size). The tape tone comes from a hash of the name, from four token pairs. It is always `aria-hidden`; the name is printed beside it. Playlists carry no album ids, so there is no cover art to draw from; a cover mosaic needs that field from the backend first.
- Size the J-card in rem, never in percentages: percentage padding resolves against the row, not the card.
- Filters and track states are crate tabs (`.crate-tab`) with `aria-pressed`. Figures sit in runs of text, never in stat tiles or pills; state is a word in a state colour.
- No motion of its own: the Library's sleeve flip stays the app's one authored motion.
- **Bolder Playlists (`.playlists-bolder`, an appended scoped block in `styles.css`).** The mixtape bench is raised into the Bolder Shelf world, scoped to `.playlists-bolder` (applied as an outer wrapper so the exact root-div class string the phone-layout test pins is untouched) so the shared `crate`, `mixtape` and `lib-*` materials other pages use stay the same. It reuses only what the foundation shipped: brass in its defined role — the Sync All to Plex primary and the `LinearProgress` bars are the theme's polished brass, and the expanded saved-playlist row wears the shared `.brass-rail`; the walnut room light with a hairline brass edge on the `.crate` and the Sync-to-Plex band; each `.mixtape` J-card given the record-sleeve treatment (inner top highlight and bottom shade, a hairline `--bw-patina` edge) ; the saved-playlist and detail metadata as `.liner-label` small-caps; the page title at full display-serif strength; and the shared `RecordRing` as the loading spinner (the saved-playlists load and the preview "Matching" state). The one measured frosted-glass moment is the open-playlist sticky track bar (`.pl-tracks-bar`) — a frame the track list scrolls under, never the background of a list — with an `@supports` guard and a near-opaque walnut fallback that keeps cream text at WCAG AA. The scope class now sits on the Workbench Playlists panel root (`.playlists-bolder.ops-split`). There is no horizontal overflow at 320/390/1440.

### System: diagnostics
- System is read-only first: one health line in the catalogue style (`.lib-title`, `.lib-catalog`, a `lib-review` pill that reads "All systems OK" in green or "N problems" in brass), the problem sentences, then Integrations and Paths as rows in the walnut crate (name, detail, state word in a state colour). No stat tiles or cards.
- Reference material (Beets plugins, Environment variables, Beets config) sits behind native `<details>` with a serif summary and a one-line hint. The first screen at 1440x900 shows the whole health picture.
- Editing Beets' config.yaml and sign-in lives in Settings (`/config#config-yaml`, `/config#security`); System links there.
- **Bolder System / Diagnostics (`.system-bolder`, an appended scoped block in `styles.css`).** The diagnostics page is raised into the Bolder Shelf world, scoped to `.system-bolder` so no other view is touched. Because it is a short read-only page, the Operate filter holds hardest here — precision over expression, calm and scannable. It reuses only what the foundation shipped: the page title (`.lib-title`) at full display-serif strength; the walnut crates (Integrations, Paths, the plugin lists) carry the room's warm light from the top and a hairline brass top edge, the same material language as the Library crate and the Jobs station; brass stays in its defined role — the primary **Mark system ready** action is the foundation's polished-brass contained button (`theme.ts`), while the `lib-review` badge keeps its shipped semantics (green "All systems OK" / brass "N problems"); the metric and section labels (the plugin/config `dt` labels and the plugin subheads) become `.liner-label` small-caps; and the shared `RecordRing` is the first-load spinner (motion-gated) in place of the bare MUI spinner. Status words keep their green/amber/red semantics. There is no glass — nothing here is an overlay, and glass never sits behind data. Behaviour is unchanged: the diagnostics content, the integration/service rows, the `healthProblems` list and its deduped "N problems" badge, Refresh / Mark system ready / Test connections / Recheck plugins, every confirmation, API call and test id, and the `.touch-controls` 44px targets. No horizontal overflow at 320/390/1440.

### Library Changes: the audit ledger
- Library Changes is a Workbench section (`views/LibraryChanges.tsx`, under the Workbench `h1`), so its title is an `h2` in `.ops-section-title`. It is a ledger, not a dashboard: open composition on rules, no stat tiles. The base ledger carries no wood (the bin above it is the Workbench's one wooden surface); the Bolder evolution (`.changes-bolder`, see the Ops-pages section) adds walnut to the **one focal object only** — the selected transaction panel, the record pulled from the shelf — while the ledger rows and diffs stay open on rules.
- The filters (Status, Operation, Search) sit over the ledger. The count line reads "N transactions" with the page range on the right, or "Transactions unknown" when the list failed, never zero.
- Each row is an `.ops-ledger-row` button with `aria-pressed`: operation, then date and counts in tabular numerals, then the summary. The status is a word in a state colour (green done or rolled back, blue running or approved, amber preview, pending or partly rolled back, red failed, cancelled or Recovery Required), never a coloured chip alone.
- The selected transaction is the one bordered panel (Oak, 1px edge, no shadow): its operation as an `h3` in the display serif, summary and id, figures as an `.ops-figures` definition list (Date, Job, Dry run, Undo, the confidences), then the actions and the Export links on a rule. Preview changes, Log and Transaction Settings follow as open `h3` sections on rules; diffs are rows on soft rules, paths in mono.
- Actions and their confirmations are unchanged: the typed DELETE ALBUM FILES dialog, the rollback `confirm`, the server-owned cancel and rollback eligibility with their reasons. Approve is the one brass fill; nothing new lives here that has a home elsewhere.
- `.changes-page` (unlayered, in `styles.css`) gives the small MUI controls 40px, 44px on coarse pointers. It exists because MUI's emotion styles are unlayered and beat the layered `.ops-page` rule.

### Login: the front door
- **Bolder Login (`.login-bolder`, an appended scoped block in `styles.css`).** A plain, trustworthy sign-in raised into the Bolder Shelf world, scoped to `.login-bolder` so nothing else moves. It reuses only what the foundation shipped: the shared `RecordRing` signature mark beside "Beets Web Manager" as the page's `h1` in the display serif (Pale Brass, pulled up to front-door scale); the walnut room light with a hairline brass edge on the panel; and the primary action's polished-brass sheen (`--bw-accent-polish`, the same gradient `theme.ts` gives contained buttons). The panel is this view's **one measured frosted-glass moment** — there is no data behind it, only the textured room, so a translucent walnut `backdrop-filter` sits behind an `@supports` guard with a near-opaque walnut fallback that keeps cream text WCAG AA. No heavy card shadow, no glow, no intro motion, no custom cursor.
- Fields are 44px Walnut-on-black inputs with the Field Border and the global focus ring, plus a soft brass focus glow (motion-gated, ≤ `--dur-hover`); 16px text below `sm` so phones do not zoom. Show/Hide is a full-height 44px text button inside the password field. Remember me is a 44px label row. Sign In is the one brass fill, full width, 44px, with the polished sheen while enabled (the disabled look is unchanged).
- Errors appear above the fields in a red panel with `role="alert"`, led by "Sign-In Error:", carrying the server's message (wrong password, rate limit) unchanged, with a red left rail so it reads as a block.
- Behaviour is unchanged: the auth/submit flow, field ids (`login-username`, `login-password`), the `name`/`autoComplete` attributes (`username` / `current-password`), the Show/Hide toggle, Remember me, the disabled-submit rule, the default username, every message and test id. No new fonts or images. No horizontal overflow at 320/390/1440.
### Settings: the one editing page
- Settings is an Operate page: scanning and precision come before expression. It uses the ops frame: `.ops-page`, an `.ops-masthead` with the `ops-title` and the library counts as an `.ops-catalog` line (no stat tiles), then `.ops-split`.
- **The index.** The split's aside is a `<nav aria-label="Settings sections">` of plain `#id` links (MusicBrainz, Music format, Plugins, config.yaml, Security). From 64rem it is a vertical list on a left rule and stays in view (`.ops-split-aside` is sticky). Below 64rem it is one row of `.ops-filter` links that scrolls sideways inside itself, never the page. Every entry is also a deep link (`/config#plugins`, `#config-yaml`, `#security`, `#musicbrainz`, `#music-format`).
- **Deep links land.** The sections load at their own pace, so a hash target is scrolled to on mount and kept at the top while the page's height changes (a `ResizeObserver`), until the reader scrolls, clicks or types, or 8 seconds pass. Sections carry `scroll-mt-20` to clear the sticky header. The last section can only rise as far as the page's end allows.
- **Sections** are open on a rule (`SettingsSection` in `views/Config.tsx`): an `h2` in `ops-section-title`, a one-line hint, the section's actions on the right, then the controls. Sub-groups stay `h3`s, lettered as `.liner-label` small-caps under the Bolder Shelf (see Bolder Settings above). No panel in a panel.
- **One wooden surface:** the preferred-format order, a `.crate` list with the rank in pale brass. Everything else is on the page background.
- Checkbox and radio rows are labels at least 40px tall (44px on coarse pointers), with the brass accent. Up and Down name their format ("Move FLAC up"). MusicBrainz gaps are `.ops-figures`, green at zero and amber otherwise, always with the number.
- No motion of its own.

## Do's and Don'ts

### Do:
- **Do** use the theme tokens (`graphite-*`, `zinc-*`, `brass-*`, `muted`, `field-border`) rather than raw hex in components.
- **Do** keep one brass primary action per decision; make the rest secondary or text buttons.
- **Do** give every screen one page title in the display serif.
- **Do** keep the 2px focus-brass ring visible on every interactive element.

### Don't:
- **Don't** reintroduce blue-grey or neutral grey surfaces; the shelf is warm.
- **Don't** use the serif on buttons, chips, numbers or table data.
- **Don't** convey job or evidence state by colour alone.
- **Don't** add shadows to panels at rest.
