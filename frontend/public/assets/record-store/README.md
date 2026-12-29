# Record store Library assets

Provenance: original assets generated for this project and supplied by the owner. Source: the owner's
design kit (Beets Record Store Production Assets). The masters, reference mockups and source files are
kept locally and are not part of the repository. No third-party textures are used.

Each file is shipped unmodified. All text, counts and controls are live HTML laid over these images;
the images themselves are decorative. One URL each, under `/assets/record-store/`.

| File | Pixels | Bytes | sha256 | Used for |
| --- | --- | --- | --- | --- |
| `neon-sign.webp` | 1086×362 | 96082 | `97f5bcf8a82c338b17c7c202c5c0a6a89614f1254e75f3dca2a1a0f6d7230330` | Header sign, sm and up |
| `neon-icon.webp` | 256×256 | 18590 | `6a050eee5c441044564a79de96b55782276973e4a2bdf1a280bd37e201181465` | Header sign on a phone |
| `alphabet-crate.webp` | 720×288 | 43120 | `8d9a353d24969fc1c870df981f53d537dbe92ea5e6ed6db8116d6c162212c4e5` | The # and A–Z crates |
| `artist-divider.webp` | 1000×274 | 27380 | `d0801f429608a7d8a393f602311f206efa7381c2b8f172b3b7376cf18300cb33` | Artist divider cards in an open crate |
| `walnut-shelf.webp` | 1600×132 | 42802 | `58c016d4782ed13139362119e84c1d72b7b28ade361bce907e31a5ebb592d509` | Recently added ledge and the Cover Flow shelf |
| `walnut-grain.webp` | 1000×333 | 45710 | `5fa4ed1fcec29c322011538c144f4dded4b4b6ac7cb56d5880b37351f7f3c656` | Divider bin rails and front lip |
| `sleeve-paper.webp` | 800×800 | 50168 | `fa9e7f41ceceb84b342b7e500f79c8d4fbfb488bc51f53ff98ac73a624aaebac` | The album back cover |
| `private-record-archive-background.webp` | 1672×941 | 49022 | `7f19ada6486f189a837b7915775f264a37fa78afc47052ed1ed1d47c4685a2da` | The archive backdrop: edge cabinets, faint shelved records (Library) |
| `header-walnut-floorboards.webp` | 1086×362 | 71108 | `8ea0ecd9ff16c9efef0d926fa613824fec59a2d64b64d7eed7fe3189ca40794d` | Header floorboards (derived, see below) |

Total 443,982 bytes.

The last two come from the owner's final Private Record Archive handoff (2026-12-28), background-only
images derived there from the owner-approved references. The archive backdrop ships byte for byte. The
header floorboards are the one file not shipped as supplied: the handoff's `header-walnut-floorboards.webp`
(2172×724, sha256 `2965b8be579a9d09717e4a437504bae807c4e534c10babe2586207e4629763e0`) re-cut so it tiles
across any header width. Each board is rotated sideways by its own offset (the tile edge is then
continuous on every board, and the image's one end discontinuity becomes a staggered butt joint, marked in
the board seam's own tone), then halved to 1086×362 (2× its 184px display height), then brightened by one linear-light gain of
1.95 on R, G and B (same chromaticity, so the hue is unchanged) so the plain wood reads at the final
mockup's L* ≈ 14 instead of the supplied file's L* ≈ 8. No pixels are invented. `frontend/tests/RecordStoreAssets.test.tsx` checks each file against this table.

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
