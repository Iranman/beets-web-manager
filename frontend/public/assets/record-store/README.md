# Record store Library assets

Provenance: original assets generated for this project and supplied by the owner. Source: the owner's
design kit (Beets Record Store Production Assets). The masters, reference mockups and source files are
kept locally and are not part of the repository. The one third-party texture is the CC0 wood albedo in
`alphabet-crate.webp` (below).

Each file is shipped unmodified unless noted below. All text, counts and controls are live HTML laid over these images;
the images themselves are decorative. One URL each, under `/assets/record-store/`.

| File | Pixels | Bytes | sha256 | Used for |
| --- | --- | --- | --- | --- |
| `neon-sign.webp` | 1086×362 | 71392 | `95e912da3b5732a8c462874b5423d62dac5b929e41e67aed90e187d2e93a1325` | Header sign, sm and up (derived, see below) |
| `neon-icon.webp` | 256×256 | 19768 | `39d30873e6b0bfabb20c69c4e72e5ffafed1cb86e42a30740c64e25ffca5aacc` | Header sign on a phone (derived, see below) |
| `alphabet-crate.webp` | 720×288 | 49604 | `cac13e3ba31d963c911b0272b5071a90380d9d27218bc930d26418f982e8ba8f` | The # and A–Z crates (derived, see below) |
| `artist-divider.webp` | 1000×274 | 27380 | `d0801f429608a7d8a393f602311f206efa7381c2b8f172b3b7376cf18300cb33` | Artist divider cards in an open crate |
| `walnut-shelf.webp` | 1600×132 | 51216 | `f3db058fe12ed9c4f8d47d12d8e4151bb9dfbd4f432b911ddc7df738de046166` | Recently added ledge and the Cover Flow shelf (derived, see below) |
| `walnut-grain.webp` | 1000×333 | 45710 | `5fa4ed1fcec29c322011538c144f4dded4b4b6ac7cb56d5880b37351f7f3c656` | Divider bin rails and front lip |
| `sleeve-paper.webp` | 800×800 | 50168 | `fa9e7f41ceceb84b342b7e500f79c8d4fbfb488bc51f53ff98ac73a624aaebac` | The album back cover |
| `private-record-archive-background.webp` | 1672×941 | 49022 | `7f19ada6486f189a837b7915775f264a37fa78afc47052ed1ed1d47c4685a2da` | The archive backdrop: edge cabinets, faint shelved records (Library) |
| `header-walnut-floorboards.webp` | 1086×362 | 72902 | `64709cb3cd8db9756329720a346443226ced2f6842a15dff4ec6947b3a8b700c` | Header floorboards (derived, see below) |

Total 437,162 bytes.

The last two come from the owner's final Private Record Archive handoff (2026-12-28), background-only
images derived there from the owner-approved references. The archive backdrop ships byte for byte. The
header floorboards are the handoff's `header-walnut-floorboards.webp` (2172×724, sha256
`2965b8be579a9d09717e4a437504bae807c4e534c10babe2586207e4629763e0`) re-cut so it tiles across any header
width, at its own exposure: each board is rotated sideways by its own offset (the tile edge is then
continuous on every board, and the image's one end discontinuity becomes a staggered butt joint, a 1px line
in the board seam's own tone), then halved to 1086×362 (2× its 184px display height). No brightness change
(the earlier 1.95× gain is gone, so the plain wood is back at the supplied L* ≈ 7) and no pixels invented.

Derived in the dark-materials pass (owner direction 2026-12-28: genuinely dark materials, no brightness
filters, light only from real sources):

- `neon-sign.webp` and `neon-icon.webp` are crops of the owner's reference neon, "Glowing Beets neon on
  walnut" (PNG 2175×723, sha256 `0eadcd36d8061b66c7a81a6bfbfabc8327715ff9aa8e59df7a72016b0e395618`; kept
  locally, not in the repository). The sign is the centre 2169×723 (exactly 3:1, 3px off each end)
  downscaled to 1086×362; the icon is the 386×386 square around the record ring (x 68–454, y 158–544)
  downscaled to 256×256. Lanczos downscale and WebP only (sharp, quality 86/88, smart subsampling: mean
  error on the tube pixels under 3 levels at 2× display size). Nothing painted, so the earlier sign's
  baked-in streaks under BEETS, detached reflections and heavy bloom are gone.
- `alphabet-crate.webp` keeps the earlier crate's geometry byte for byte in alpha (same 720×288 canvas,
  same transparent padding, records and blank divider card untouched). Only the wood changed: its albedo
  is a genuinely dark, satin, fine-grain stained hardwood photograph, ambientCG **Wood067** (CC0 1.0,
  https://ambientcg.com/a/Wood067, `Wood067_1K-JPG_Color.jpg`, sha256
  `91a758b06ee054a80735da449434da8b3b264c272e8c3f2763195551ef351076`), multiplied by the old crate's own
  shading (its luminance, smoothed on the plank face so its light-wood grain does not double up, kept sharp
  on the bevels). The plank face renders at the texture's own exposure, L* ≈ 14 (the old honey crate was
  L* ≈ 23); no gain or darkening filter was applied to a light texture.

- `walnut-shelf.webp` keeps the earlier shelf's alpha and lighting (its lamp pools, bevel highlight and
  front-edge shade); only the wood changed, the same way as the crate: the albedo is ambientCG **Wood067**
  at 2K (CC0 1.0, `Wood067_2K-JPG_Color.jpg`, sha256
  `4fcceb04809502a439281b929d7c42624a599ad532909c2cf01193fcfeff1f58`), foreshortened 3:1 on the top face
  (seen at a low angle) and square on the front edge, multiplied by the old shelf's own shading (smoothed on
  the two flat faces, sharp on the bevels and ends). Top face L* ≈ 12 at the texture's own exposure (the old
  shelf was L* ≈ 24); no gain or darkening filter.

`frontend/tests/RecordStoreAssets.test.tsx` checks each file against this table.

## Placeholders (`placeholders/`)

Shown only where real art is missing: an album with no cover, an artist with no photo. Original generated
textures supplied by the owner (record-store artwork placeholder kit, 2026-12-28): not photographs of real
artists and not copies of any album artwork. They are blank; the title and name are live HTML text printed
over them. The kit's source PNGs, its walnut banner and its preview page are not part of the repository.

| File | Pixels | Bytes | sha256 | Used for |
| --- | --- | --- | --- | --- |
| `placeholders/album-placeholder-ivory.webp` | 768×768 | 47616 | `874c61e709767c361ca84c29309d00dcfa3a82ea85e175cef5e4f9a9cdd09831` | Missing album cover |
| `placeholders/album-placeholder-ivory-small.webp` | 256×256 | 2404 | `72d2c721e7251719f7a25c1a591ca8572148f9f4429cc22ff6dbd24a1a3bad91` | Missing album cover, frames up to 128 px |
| `placeholders/artist-placeholder-oxblood.webp` | 768×768 | 113868 | `0f14dbda3f103379af70e2adf0f6ff2e9a456c5b309fe0cf8ba2fbe55797bdf9` | Missing artist photo |
| `placeholders/artist-placeholder-oxblood-small.webp` | 256×256 | 2568 | `e08c31e43b3798d964aacebda221fca362e2e3fa73654b4cf6d90ad82730633f` | Missing artist photo, frames up to 128 px |

Total 166,456 bytes. Placeholders are presentation only: never embedded in audio files, written to the music
library, synced to Plex or submitted to MusicBrainz or the Cover Art Archive, and never counted as real art
(missing-art status ignores them). The shared component is `frontend/src/components/SleeveArt.tsx`
(`Artwork`, `SleeveArt`, `AlbumPlaceholder`, `ArtistPlaceholder`, `useArtSource`): real art first, the
placeholder only when no real URL loads, and a new or cache-busted URL brings real art back.
