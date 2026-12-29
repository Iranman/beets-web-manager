# Record store Library assets

Provenance: original artwork generated for this project and supplied by the owner as approved production
artwork (the Record Store Production Assets kit, the Private Record Archive handoff and the artwork
placeholder kit). The masters, reference mockups and source files are kept locally and are not part of the
repository. No third-party textures are used.

**The asset rule** (DESIGN.md "Owner artwork only"): these files are the owner's approved artwork, not
references to recreate. A file is shipped either exactly as supplied or derived from a supplied file by
crop, uniform resize, seamless re-cut for tiling, or WebP encoding only: never recoloured, re-textured,
filtered, brightened or stretched, and never replaced by CSS, SVG or generated graphics. A missing or
unsuitable asset is asked of the owner, who approves new artwork and exports it to the git-ignored
`docs/design/approved/` folder. All text, counts and controls are live HTML laid over these images; the
images are decorative. One URL each, under `/assets/record-store/`.

`frontend/tests/RecordStoreAssets.test.tsx` checks every shipped file against this table: its sha256, and that
its derivation uses only the allowed operations (with the local design packages present, it also checks that
each "as supplied" file is byte for byte one of them).

| File | Pixels | Bytes | sha256 | Source sha256 | Derivation | Used for |
| --- | --- | --- | --- | --- | --- | --- |
| `neon-sign.webp` | 768×256 | 160560 | `1503e91e8561751c10066228608182a8ae2eba2aac25623fa097f12edc623221` | `4cbab2b282722d550dcfb9d9aa976f796c2b49fdd595523db9908a07ee276eff` | resize + webp encode | Header sign from sm up; Login and first-run (REQ-4, transparent) |
| `neon-icon.webp` | 256×256 | 104816 | `8940251578556593ea66c9f68ba221dfd1cef33e8bc4e9d63c806023bc116fc0` | `4cbab2b282722d550dcfb9d9aa976f796c2b49fdd595523db9908a07ee276eff` | crop + resize | Header sign on a phone (the record ring of REQ-4) |
| `header-walnut-floorboards.webp` | 1086×362 | 72902 | `64709cb3cd8db9756329720a346443226ced2f6842a15dff4ec6947b3a8b700c` | `2965b8be579a9d09717e4a437504bae807c4e534c10babe2586207e4629763e0` | seamless re-cut + resize | Header floorboards |
| `alphabet-crate.webp` | 720×288 | 170336 | `139119bf547e8ee6485c034a5cf9b34b8c7824f5671069cf997a723cf8b9ecd5` | `139119bf547e8ee6485c034a5cf9b34b8c7824f5671069cf997a723cf8b9ecd5` | as supplied | The # and A–Z crates (REQ-1, dark-stained) |
| `artist-divider.webp` | 1000×274 | 27380 | `d0801f429608a7d8a393f602311f206efa7381c2b8f172b3b7376cf18300cb33` | `d0801f429608a7d8a393f602311f206efa7381c2b8f172b3b7376cf18300cb33` | as supplied | Artist divider cards in an open crate; List-view letter tabs |
| `walnut-shelf.webp` | 3008×124 | 250288 | `be70b8e042efdf467850f8b860209cecf5759c0dda6f696e7fb4631b7b0a7de2` | `be70b8e042efdf467850f8b860209cecf5759c0dda6f696e7fb4631b7b0a7de2` | as supplied | Recently added ledge and the Cover Flow shelf (REQ-2, dark wood) |
| `walnut-grain.webp` | 1000×333 | 45710 | `5fa4ed1fcec29c322011538c144f4dded4b4b6ac7cb56d5880b37351f7f3c656` | `5fa4ed1fcec29c322011538c144f4dded4b4b6ac7cb56d5880b37351f7f3c656` | as supplied | Divider bin rails and lip (the open crate) |
| `sleeve-paper.webp` | 800×800 | 50168 | `fa9e7f41ceceb84b342b7e500f79c8d4fbfb488bc51f53ff98ac73a624aaebac` | `fa9e7f41ceceb84b342b7e500f79c8d4fbfb488bc51f53ff98ac73a624aaebac` | as supplied | The album back cover |
| `private-record-archive-background.webp` | 1672×941 | 49022 | `7f19ada6486f189a837b7915775f264a37fa78afc47052ed1ed1d47c4685a2da` | `7f19ada6486f189a837b7915775f264a37fa78afc47052ed1ed1d47c4685a2da` | as supplied | The archive backdrop, where the viewport leaves margin |
| `placeholders/album-placeholder-ivory.webp` | 768×768 | 47616 | `874c61e709767c361ca84c29309d00dcfa3a82ea85e175cef5e4f9a9cdd09831` | `874c61e709767c361ca84c29309d00dcfa3a82ea85e175cef5e4f9a9cdd09831` | as supplied | Missing album cover |
| `placeholders/album-placeholder-ivory-small.webp` | 256×256 | 2404 | `72d2c721e7251719f7a25c1a591ca8572148f9f4429cc22ff6dbd24a1a3bad91` | `72d2c721e7251719f7a25c1a591ca8572148f9f4429cc22ff6dbd24a1a3bad91` | as supplied | Missing album cover, frames up to 128 px |
| `placeholders/artist-placeholder-oxblood.webp` | 768×768 | 113868 | `0f14dbda3f103379af70e2adf0f6ff2e9a456c5b309fe0cf8ba2fbe55797bdf9` | `0f14dbda3f103379af70e2adf0f6ff2e9a456c5b309fe0cf8ba2fbe55797bdf9` | as supplied | Missing artist photo |
| `placeholders/artist-placeholder-oxblood-small.webp` | 256×256 | 2568 | `e08c31e43b3798d964aacebda221fca362e2e3fa73654b4cf6d90ad82730633f` | `e08c31e43b3798d964aacebda221fca362e2e3fa73654b4cf6d90ad82730633f` | as supplied | Missing artist photo, frames up to 128 px |

Total 1,097,638 bytes (931,182 record store, 166,456 placeholders).

## Derivations

- `alphabet-crate.webp` (REQ-1), `walnut-shelf.webp` (REQ-2) and `neon-sign.webp` (REQ-4) are the owner's
  approved dark-materials and transparent-neon artwork (the "Beets Dark Artwork" handoff, 2026-12-29, exported
  to `docs/design/approved/`; its SHA256SUMS were verified before and after integration). The crate and shelf ship
  byte for byte as delivered, lossless WebP with real alpha. The neon (delivered 2172×724, 1,006,122 bytes)
  ships as one uniform Lanczos resize to 768×256, the largest size it is drawn at (384 CSS px wide on
  Login and first-run, at 2x DPR; the header draws it at 245 px), saved as lossless WebP (`exact`, alpha
  kept): 160,560 bytes, pixel error 0 against the resize. No crop, colour or other edit (owner, 2026-12-29). They replace the interim honey crate and shelf and the
  earlier neon, which was a crop of the owner's walnut-backed reference; the neon is now composited normally
  over the header boards (no blend, mask, filter or shadow).
- `neon-icon.webp` is a crop of the delivered full-size `neon-sign.webp` (source sha256 above): the square x 81–440, y 172–531 (359×359, centred on
  the record ring's tube, centre 260.5, 352; its right edge sits at the lowest glow column between the ring and
  the B), Lanczos downscaled to 256×256 and saved as lossless WebP. Nothing painted or masked: the crop's edges
  cut through the transparent glow (mean alpha at the right edge 73 of 255, about 30 at the other three).
- `header-walnut-floorboards.webp` is the Private Record Archive handoff's `header-walnut-floorboards.webp`
  (2172×724, sha256 above) re-cut so it tiles across any header width, at its own exposure: each board is
  rotated sideways by its own offset (the tile edge is then continuous on every board, and the image's one
  end discontinuity becomes a staggered butt joint, a 1px line in the board seam's own tone), then halved to
  1086×362 (2× its 184px display height). No brightness change and no pixels invented (linear gain against
  the supplied file 0.993).

## Placeholders (`placeholders/`)

Shown only where real art is missing: an album with no cover, an artist with no photo. Original generated
textures supplied by the owner (record-store artwork placeholder kit, 2026-12-28): not photographs of real
artists and not copies of any album artwork. They are blank; the title and name are live HTML text printed
over them. The kit's source PNGs, its walnut banner and its preview page are not part of the repository.

Placeholders are presentation only: never embedded in audio files, written to the music
library, synced to Plex or submitted to MusicBrainz or the Cover Art Archive, and never counted as real art
(missing-art status ignores them). The shared component is `frontend/src/components/SleeveArt.tsx`
(`Artwork`, `SleeveArt`, `AlbumPlaceholder`, `ArtistPlaceholder`, `useArtSource`): real art first, the
placeholder only when no real URL loads, and a new or cache-busted URL brings real art back.
