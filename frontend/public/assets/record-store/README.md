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
| `neon-sign.webp` | 1086×362 | 71392 | `95e912da3b5732a8c462874b5423d62dac5b929e41e67aed90e187d2e93a1325` | `0eadcd36d8061b66c7a81a6bfbfabc8327715ff9aa8e59df7a72016b0e395618` | crop + resize | Header sign from sm up; Login and first-run |
| `neon-icon.webp` | 256×256 | 19768 | `39d30873e6b0bfabb20c69c4e72e5ffafed1cb86e42a30740c64e25ffca5aacc` | `0eadcd36d8061b66c7a81a6bfbfabc8327715ff9aa8e59df7a72016b0e395618` | crop + resize | Header sign on a phone |
| `header-walnut-floorboards.webp` | 1086×362 | 72902 | `64709cb3cd8db9756329720a346443226ced2f6842a15dff4ec6947b3a8b700c` | `2965b8be579a9d09717e4a437504bae807c4e534c10babe2586207e4629763e0` | seamless re-cut + resize | Header floorboards |
| `alphabet-crate.webp` | 720×288 | 43120 | `8d9a353d24969fc1c870df981f53d537dbe92ea5e6ed6db8116d6c162212c4e5` | `8d9a353d24969fc1c870df981f53d537dbe92ea5e6ed6db8116d6c162212c4e5` | as supplied | The # and A–Z crates (interim: REQ-1 dark-stained maple pending) |
| `artist-divider.webp` | 1000×274 | 27380 | `d0801f429608a7d8a393f602311f206efa7381c2b8f172b3b7376cf18300cb33` | `d0801f429608a7d8a393f602311f206efa7381c2b8f172b3b7376cf18300cb33` | as supplied | Artist divider cards in an open crate; List-view letter tabs |
| `walnut-shelf.webp` | 1600×132 | 42802 | `58c016d4782ed13139362119e84c1d72b7b28ade361bce907e31a5ebb592d509` | `58c016d4782ed13139362119e84c1d72b7b28ade361bce907e31a5ebb592d509` | as supplied | Recently added ledge and the Cover Flow shelf (interim: REQ-2 dark shelf pending) |
| `walnut-grain.webp` | 1000×333 | 45710 | `5fa4ed1fcec29c322011538c144f4dded4b4b6ac7cb56d5880b37351f7f3c656` | `5fa4ed1fcec29c322011538c144f4dded4b4b6ac7cb56d5880b37351f7f3c656` | as supplied | Divider bin rails and lip; List-view crate, A–Z tabs, view toggles, letter-divider boards |
| `sleeve-paper.webp` | 800×800 | 50168 | `fa9e7f41ceceb84b342b7e500f79c8d4fbfb488bc51f53ff98ac73a624aaebac` | `fa9e7f41ceceb84b342b7e500f79c8d4fbfb488bc51f53ff98ac73a624aaebac` | as supplied | The album back cover |
| `private-record-archive-background.webp` | 1672×941 | 49022 | `7f19ada6486f189a837b7915775f264a37fa78afc47052ed1ed1d47c4685a2da` | `7f19ada6486f189a837b7915775f264a37fa78afc47052ed1ed1d47c4685a2da` | as supplied | The archive backdrop, where the viewport leaves margin |
| `placeholders/album-placeholder-ivory.webp` | 768×768 | 47616 | `874c61e709767c361ca84c29309d00dcfa3a82ea85e175cef5e4f9a9cdd09831` | `874c61e709767c361ca84c29309d00dcfa3a82ea85e175cef5e4f9a9cdd09831` | as supplied | Missing album cover |
| `placeholders/album-placeholder-ivory-small.webp` | 256×256 | 2404 | `72d2c721e7251719f7a25c1a591ca8572148f9f4429cc22ff6dbd24a1a3bad91` | `72d2c721e7251719f7a25c1a591ca8572148f9f4429cc22ff6dbd24a1a3bad91` | as supplied | Missing album cover, frames up to 128 px |
| `placeholders/artist-placeholder-oxblood.webp` | 768×768 | 113868 | `0f14dbda3f103379af70e2adf0f6ff2e9a456c5b309fe0cf8ba2fbe55797bdf9` | `0f14dbda3f103379af70e2adf0f6ff2e9a456c5b309fe0cf8ba2fbe55797bdf9` | as supplied | Missing artist photo |
| `placeholders/artist-placeholder-oxblood-small.webp` | 256×256 | 2568 | `e08c31e43b3798d964aacebda221fca362e2e3fa73654b4cf6d90ad82730633f` | `e08c31e43b3798d964aacebda221fca362e2e3fa73654b4cf6d90ad82730633f` | as supplied | Missing artist photo, frames up to 128 px |

Total 588,720 bytes (422,264 record store, 166,456 placeholders).

## Derivations

- `neon-sign.webp` and `neon-icon.webp` are crops of the owner's reference neon, "Glowing Beets neon on
  walnut" (PNG 2175×723, sha256 above; kept locally, not in the repository), which the owner approved as the
  corrected sign. The sign is the centre 2169×723 (exactly 3:1, 3px off each end) downscaled to 1086×362;
  the icon is the 386×386 square around the record ring (x 68–454, y 158–544) downscaled to 256×256.
  Lanczos downscale and WebP only (mean error against the reference crop about 3 levels, from the resize and
  encode). Nothing painted. In the header a feathered mask and a `lighten` blend fade the sign's own baked
  walnut into the boards (asset audit C1, accepted as interim); both go when the owner's transparent neon
  (REQ-4) arrives.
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
