# Performance with large libraries

Community question: *"Can it handle a large amount of imports without getting sluggish?"*

Short answer, from the measurements below (GitHub's standard 4 vCPU runner, embedded Beets, real image):

- **Imports do not slow down as the library grows.** 300 files (25 albums) import at about 150 files a minute whether the library holds 5k, 25k or 50k tracks.
- **Day-to-day browsing is fast once the library view is cached.** On a 50k-track library, opening the Library page usually takes 50 to 300 ms, track search 200 to 240 ms, an album's tracks 15 ms, and the header counts 10 ms.
- **It does get sluggish for a while after a start, an import or a cache expiry, and the pause grows with library size.** The first Library open after a container start takes 1.8 s at 5k, 8.3 s at 25k and 17 s at 50k, because it builds the whole library view. Until the background disk check stores its result, the next Library opens built that view again (1.9 s, 9.6 s and 18 s), and so did the first two opens after an import (up to 24 s at 50k). The paged item list `/api/library?limit=100` read the entire library on its first call (6.8 s, 25 s and 51 s). Profiling found no lock that makes unrelated requests wait: those requests did the slow work themselves (finding 1). Light requests do run 5 to 10 times slower while the disk check uses the CPU, but they still finish in tens to hundreds of milliseconds.
- Memory grows with the library: peak app RSS was 325 MB at 5k, 877 MB at 25k and 1.5 GB at 50k.

## Results

Run [52034768030](https://github.com/Iranman/beets-web-manager/actions/runs/52034768030), image built from commit `90118c7c` ([PR #980](https://github.com/Iranman/beets-web-manager/pull/980)), 2026-12-26. Each size ran on a separate `ubuntu-latest` runner (image `ubuntu26 20261214.36.1`, 4 vCPU, 15.6 GB RAM):

| Size | CPU |
|---|---|
| 5k | AMD EPYC 7763 |
| 25k | AMD EPYC 9V74 |
| 50k | AMD EPYC 9V74 |

The CPU model differs between runs, so a difference of a few percent between sizes is noise.

The generated libraries:

| Size | Items | Albums | Singletons | Multi-disc | Compilations | Duplicate albums | No MB IDs | Missing files |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 5k | 5,084 | 411 | 150 | 35 | 15 | 7 | 22 | 105 |
| 25k | 25,468 | 2,059 | 750 | 219 | 90 | 39 | 117 | 534 |
| 50k | 51,152 | 4,137 | 1,500 | 411 | 204 | 96 | 213 | 1,025 |

Response times are p50 / p95 over 20 requests, in ms. Rows marked *UI* are requests the web app makes; the others are API-only endpoints that the current UI does not call.

| Request | 5k | 25k | 50k |
|---|---:|---:|---:|
| First Library open after start (cold), *UI* | 1,781 | 8,321 | 17,423 |
| Library open `/api/library?include_disk_only=1`, *UI* | 27 / 1,900 | 38 / 9,631 | 109 / 18,431 |
| Track search `…&include_tracks=1`, *UI* | 29 / 34 | 102 / 117 | 217 / 239 |
| Header counts `/api/stats`, *UI* | 3 / 71 | 5 / 292 | 12 / 566 |
| Album tracks `/api/albums/<id>/tracks`, *UI* | 20 / 24 | 14 / 16 | 15 / 18 |
| Review Queue `/api/import/review-queue?limit=50`, *UI* | 1 / 8 | 1 / 2 | 1 / 2 |
| Paged items `/api/library?limit=100` | 3 / 6,815 | 2 / 25,060 | 2 / 50,834 |
| Artists `/api/artists` | 2 / 2 | 2 / 3 | 3 / 361 |
| Albums page `/api/albums?limit=100` | 179 / 224 | 629 / 946 | 1,293 / 1,650 |
| Albums filter `/api/albums?q=<artist>` | 5 / 8 | 4 / 6 | 6 / 7 |
| Search `/api/search?q=<artist>` | 96 / 106 | 89 / 95 | 129 / 135 |
| Library open after the import, *UI* | 27 / 3,140 | 38 / 12,486 | 68 / 24,097 |

For the Library opens, the paged items, the header counts and the artists, every p95 above about 1 s comes from the first one to three requests after the cold start or after the import; the remaining requests in that series were fast. `/api/albums?limit=100` is the exception: it is slow on every request (p50 1.29 s at 50k), because it reads every album (finding 5). The per-request times are in the run's JSON artifacts (`samples_ms`).

| | 5k | 25k | 50k |
|---|---:|---:|---:|
| Bulk import: 300 files, 25 albums, all imported | 120.5 s, **149 files/min** | 118.0 s, **153 files/min** | 120.9 s, **149 files/min** |
| Response size, Library open | 0.45 MB | 2.3 MB | 4.6 MB |
| Response size, track search | 2.1 MB | 10.5 MB | 21.0 MB |
| App RSS peak (reads, then after the import) | 247 / 325 MB | 803 / 877 MB | 1,272 / 1,545 MB |
| CPU during reads, mean | 99% | 99% | 99% |
| Boot to healthy | 2.5 s | 2.0 s | 2.0 s |
| Library generation (not part of the app) | 31 s | 52 s | 81 s |

A CPU figure of 100% means one core is busy. Requests are served by one Python process.

## What was measured, and how

`scripts/bench/run_bench.py`, run by the manual `perf-bench` workflow (`.github/workflows/perf-bench.yml`), does this for each size:

1. **Build the image** from the checkout with the repository `Dockerfile`, the same build that is published.
2. **Generate the library** (`scripts/bench/gen_library.py`) inside that image while the app is stopped. Every track is a real Beets item created through Beets' own API (`Library.add_album` / `Library.add`), never through sqlite3. The shape is deterministic: about 12 tracks per album and 4 albums per artist, 10% two-disc albums, 5% Various Artists compilations, 3% singletons, 5% albums without MusicBrainz IDs, 2% duplicated albums (the same release group in a second folder) and 2% tracks with no file on disk.
   - **Audio choice.** Each library file is a copy of one tiny real FLAC (0.1 s, mono, about 10 KB) with 8 unique trailing bytes. Anything that opens a file gets real audio and no two files hash alike, and 50k tracks need about 600 MB of disk. Encoding 50k files, or rewriting their tags, would take most of the run, and nothing measured here compares file tags with the database. The 300 import files are separate encodes (1 s, stereo, 44.1 kHz, with real tags), because the importer reads and fingerprints them.
3. **Start the image** with the generated folders mounted as `/config`, `/music`, `/downloads` and `/web-manager-data`, on an `--internal` Docker network. The app cannot reach the internet. Beets' MusicBrainz client is pointed at `scripts/bench/fake_musicbrainz.py`, a small stand-in on the same network that answers for the 25 import albums, so the import is a real import into the library. Every other provider (AcoustID, cover art, and so on) fails fast as unreachable. The numbers measure Web Manager, not MusicBrainz's rate limit.
4. **Measure.** The cold first Library open, then 20 sequential requests to each endpoint above. Then `POST /api/import` on the 300-file folder; the run fails unless the job succeeds and Beets reports albums imported. Then the Library, albums and Review Queue requests again. A sampler records `docker stats` (CPU, container memory) and `docker top` (app RSS) every second, per phase.

The import timing covers the whole job: the audio-format check, the Beets import with chroma fingerprinting (`fpcalc`), the copy into `/music`, and Web Manager's bookkeeping. It does not include real MusicBrainz latency. On the public MusicBrainz server, Beets waits about one second between requests, which adds a few seconds per album.

## Reproduce

In GitHub: Actions › **perf-bench** › Run workflow (input `sizes`, default `[5000, 25000, 50000]`). On a pull request, add the `perf-bench` label. Each size uploads `bench-<size>.json` (every number, plus the per-request times) and `bench-<size>.md`, and writes the table to the job summary.

Locally, on Linux with Docker:

```sh
docker build --build-arg VCS_REF=$(git rev-parse HEAD) -t beets-web-manager:bench .
python3 scripts/bench/run_bench.py --tracks 25000 --image beets-web-manager:bench \
    --work /tmp/bwm-bench --out /tmp/bench-25000.json
```

`--work` is deleted and recreated. `run_bench.py` refuses a folder that is not empty and lacks the `.bwm-bench-work` marker that a previous run left. Still, never point it at a real library. The generator also refuses to write into a database that already exists. On Docker Desktop (macOS, Windows) add `--no-internal`, which publishes the app on a free `127.0.0.1` port instead of using an internal network. The container and network names are unique per run, so parallel runs do not collide and a run never removes containers it did not create. Bind mounts there are much slower than on Linux, so the import is slower too.

This is a measurement, not a gate. Nothing fails a PR on these numbers.

## Findings

Each finding has its evidence from the run above, and a suggested owner. None of them is fixed in this PR; the fixes are linked where they exist.

1. **Requests after a cold Library open or an import repeat a whole-library read.** Profiling (cProfile and py-spy at 25k, and a contention test inside the image) found no lock that serialises requests; the server runs 8 threads. There are two causes, and each slow request did the work itself:
   - The engine-only tree served while the cache is cold was never kept. Every Library open until the background disk reconciliation stored its result (`_schedule_library_reconcile`, `backend/library_service.py`) built the whole tree again, at the same time as the reconciliation: 1.9 s, 9.6 s and 18.4 s for the open after the cold one, and 17 s then 24 s for the first two opens after the import at 50k.
   - `/api/library?limit=100` sliced a stock `/item/` read of the whole library (`BeetsAdapter.get_items_page`). That read serialises every field, loads each item's album and stats every file: 6.8 s, 25 s and 51 s. Its 5 s cache made the next 19 requests take 2 ms, which made it look like "the first request after the open waits".

   Light requests slow down too while the reconciliation runs, but by much less. At 25k, an album read went from about 25 ms to about 130 ms, and up to 1.2 s for one that waited on Beets' own database lock during the reconciliation's bulk read. Fixed in PR #994: the cold tree is built once per cache generation, and the paged read uses the fields-limited read. On the same workflow, the open after the cold one went to 10, 27 and 67 ms and the first paged read to 0.8, 3.2 and 10.5 s. The first open after a start or an import still pays one build (finding 2). Owner: `backend-architecture-engineer`. The cheaper Beets reads go to `beets-integration-engineer`.
2. **The Library tree is rebuilt in full, and its cost grows linearly with library size.** The cold tree took 1.8 s, 8.3 s and 17.4 s. The cache is invalidated by every import (`_invalidate_lib_cache`) and expires after `_LIB_CACHE_TTL` = 180 s, so a library that keeps importing keeps paying this. Owner: `backend-architecture-engineer`.
3. **The whole library goes to the browser.** Library open downloads the full artist/album tree: 4.6 MB at 50k. Typing a track search fetches the tree again with every track (`include_tracks=1`): 21 MB at 50k, 10.5 MB at 25k. Search is then filtered in the browser (`frontend/src/views/Library.tsx`, `loadLibrary` and `loadTrackRows`). This is network and memory cost on every visit, and it is heavier on a phone or a remote connection. Owners: `frontend-ux-engineer` and `backend-architecture-engineer` (a paged or server-side search API).
4. **App memory grows with library size.** Peak RSS was 325 MB at 5k, 877 MB at 25k and 1,545 MB at 50k, and at 50k it was about 270 MB higher after the import and the second round of reads than before. The cached tree and the include-tracks tree are held in the process. At 100k this extrapolates to about 3 GB, which matters on small NAS boxes. Owner: `backend-architecture-engineer`.
5. **`/api/albums?limit=100` reads every album to return 100.** It took 179 ms, 629 ms and 1,293 ms: linear in album count although the page size is fixed. `routes_library.albums()` iterates `lib.albums()` and stops after `limit` rows, but Beets has already fetched every row. The UI does not call it today; any API client does. Owner: `backend-architecture-engineer`.
6. **Requests are served one CPU core at a time.** The mean CPU during the read phase was 99% (one core) on a 4-vCPU runner, and the peak was 155%. A slow request (findings 1 and 2) therefore slows every other user and tab while it runs. Owner: `backend-architecture-engineer`. This is an observation for capacity planning, not a bug on its own.
7. **With the shipped `config.yaml.example`, a perfect MusicBrainz match on untagged files is not a strong match.** Files without a `data_source` tag, with two metadata sources loaded (`musicbrainz` and `chroma`), get Beets' `data_source` mismatch penalty. On a release whose title, artist, tracks and lengths all match exactly, the distance was 0.121, all of it the `data_source` penalty (on the tracks and on the album), above the strong-match threshold of 0.04. So `POST /api/import` (`beet import -q`, quiet fallback skip) left every folder for Review. The benchmark sets `musicbrainz.data_source_mismatch_penalty: 0.0` in its own config so that it measures imports, and the comment in `run_bench.py` says so. Whether the shipped config should do the same is a matching decision. PR #992 proposes lifting the penalty for MusicBrainz in the shipped configs. Owner: `music-identity-engineer`, with `beets-integration-engineer` for the config.

Not found: no unnecessary polling or repeated calls show up in these API measurements. The browser's own request pattern was not profiled; the frontend time-to-interactive work was dropped from this scope. The Review Queue, album tracks and stats requests stay flat as the library grows. Import throughput does not depend on library size.
