"""Library snapshot: disk reads per simulated day, before and after ARCH-031. Benchmark tool only.

    python scripts/bench/library_snapshot_day.py [--artists 1100] [--albums 13] [--tracks 7]
                                                 [--beets-tracks 3000] [--old-walks 43] [--out day.json]

Builds a synthetic music folder in a throwaway temp folder (empty files; the
walk only lists names), fakes Beets in-process and counts every os.scandir
call and directory entry the Library code reads:

* one full walk, one targeted update after an import, one after a
  metadata-only change, one hourly top-level folder check;
* a simulated day under the new policy: one full walk, the hourly checks,
  page loads (every tenth with ?refresh=1) and the targeted updates the
  day's changes cause;
* the old policy: ``--old-walks`` full walks (43 is what production's job
  history showed on 2026-12-28), page loads otherwise free.

It also writes the snapshot file to the temp folder to report its size.
Never point it at a real library: it creates and deletes its own folder.
"""
import argparse
import json
import os
import platform
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import backend.app_runtime as runtime  # noqa: E402
import backend.library_service as ls  # noqa: E402
import backend.library_snapshot as snap  # noqa: E402
from backend.beets_adapter import RemoteAlbum, RemoteItem  # noqa: E402


class Counter:
    def __init__(self):
        self.scandirs = 0
        self.entries = 0
        self._real = os.scandir

    def __call__(self, path="."):
        self.scandirs += 1
        it = self._real(path)
        counter = self

        class Wrapped:
            def __enter__(self):
                self._it = it.__enter__()
                return self

            def __exit__(self, *exc):
                return it.__exit__(*exc)

            def __iter__(self):
                for entry in self._it:
                    counter.entries += 1
                    yield entry

        return Wrapped()

    def take(self):
        out = {"scandir_calls": self.scandirs, "entries_read": self.entries}
        self.scandirs = self.entries = 0
        return out


def build(root: Path, artists: int, albums: int, tracks: int, beets_tracks: int):
    items, album_rows = [], []
    iid = aid = 0
    for a in range(artists):
        artist = f"Artist {a:04d}"
        for b in range(albums):
            folder = root / artist / f"Album {b:02d}"
            folder.mkdir(parents=True)
            for t in range(tracks):
                name = f"{t + 1:02d}.flac"
                (folder / name).touch()
                if iid < beets_tracks:
                    if t == 0:
                        aid += 1
                        album_rows.append({"id": aid, "albumartist": artist, "album": f"Album {b:02d}",
                                           "mb_albumid": f"m{aid}"})
                    iid += 1
                    items.append({"id": iid, "album_id": aid, "path": f"{artist}/Album {b:02d}/{name}",
                                  "title": f"T{iid}", "track": t + 1, "disc": 1, "tracktotal": tracks,
                                  "albumartist": artist, "artist": artist, "album": f"Album {b:02d}", "year": 2000})
    return items, album_rows


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--artists", type=int, default=1100)
    ap.add_argument("--albums", type=int, default=13)
    ap.add_argument("--tracks", type=int, default=7)
    ap.add_argument("--beets-tracks", type=int, default=3000)
    ap.add_argument("--old-walks", type=int, default=43)
    ap.add_argument("--page-loads", type=int, default=300)
    ap.add_argument("--imports", type=int, default=30, help="artist folders changed by imports in the day")
    ap.add_argument("--edits", type=int, default=20, help="metadata-only changes in the day")
    ap.add_argument("--out", default="")
    args = ap.parse_args(argv)

    with tempfile.TemporaryDirectory(prefix="bwm-snapshot-bench-") as tmp:
        base = Path(tmp)
        root = base / "music"
        t0 = time.monotonic()
        items, albums = build(root, args.artists, args.albums, args.tracks, args.beets_tracks)
        built_in = time.monotonic() - t0
        fake = mock.Mock()
        fake.items.side_effect = lambda q=None, fields=None: [RemoteItem(dict(r)) for r in items]
        fake.albums.side_effect = lambda q=None, fields=None: [RemoteAlbum(dict(r), adapter=object()) for r in albums]
        counter = Counter()
        no_jobs = mock.Mock()
        no_jobs.find_duplicate.return_value = None
        no_jobs.all.return_value = []
        no_jobs.start_python.side_effect = AssertionError("a page load started a job")
        patches = [mock.patch.object(ls, "MUSIC_ROOT", root), mock.patch.object(runtime, "MUSIC_ROOT", root),
                   mock.patch.object(ls, "lib", fake), mock.patch.object(ls, "jobs", no_jobs),
                   mock.patch.object(ls, "_load_pending_reviews", return_value=[]),
                   mock.patch.object(ls, "_attach_artist_image_cache_urls", lambda artists: None),
                   mock.patch.object(ls.beets_adapter, "get_stats", return_value={"albums": len(albums),
                                                                                  "items": len(items)}),
                   mock.patch.object(ls.beets_adapter, "get_artists", return_value=[]),
                   mock.patch.object(snap, "SNAPSHOT_FILE", base / "snap" / "snapshot.json.gz"),
                   mock.patch.object(snap, "STATE_FILE", base / "snap" / "state.json"),
                   mock.patch.object(runtime, "LIDARR_KEY", ""),
                   mock.patch("os.scandir", side_effect=counter)]
        for p in patches:
            p.start()
        ls.library_cache.invalidate()
        ls._snapshot_store.update(listings={}, item_paths={}, top_mtimes={}, full_built_at=0.0)
        ls._snapshot_runtime.update(loaded=False, persist=True, state={}, last_targeted_at=0.0, targeted_failures=0)
        try:
            def timed(scope):
                start = time.monotonic()
                with ls._snapshot_walk_lock:
                    run = ls._run_library_snapshot_update(scope, "bench", [])
                return {**counter.take(), "seconds": round(time.monotonic() - start, 3),
                        "folders_examined": run["folders_examined"]}

            full = timed("full")
            snapshot_bytes = snap.snapshot_file_size()
            state_bytes = snap.STATE_FILE.stat().st_size

            # An import into one artist folder.
            folder = root / "Artist 0007" / "New Album"
            folder.mkdir()
            (folder / "01.flac").touch()
            items.append({"id": 10 ** 6, "album_id": 0, "path": "Artist 0007/New Album/01.flac", "title": "New",
                          "track": 1, "disc": 1, "tracktotal": 1, "albumartist": "Artist 0007",
                          "artist": "Artist 0007", "album": "New Album", "year": 2026})
            ls._invalidate_lib_cache([str(folder)])
            targeted_import = timed("targeted")

            items[0]["title"] = "Edited"
            ls._invalidate_lib_cache()
            targeted_edit = timed("targeted")

            start = time.monotonic()
            snap.top_level_mtimes(ls._snapshot_root())
            folder_check = {**counter.take(), "seconds": round(time.monotonic() - start, 4),
                            "stats": args.artists}

            start = time.monotonic()
            for i in range(args.page_loads):
                ls.get_library_payload(force=(i % 10 == 0), block=False)
            page_loads = {**counter.take(), "count": args.page_loads,
                          "seconds_each": round((time.monotonic() - start) / args.page_loads, 4)}
        finally:
            for p in reversed(patches):
                p.stop()
            ls.library_cache.invalidate()
            ls._snapshot_runtime.update(loaded=False, persist=False, state={})

    def day(full_walks, imports, edits, checks):
        scans = full_walks * full["scandir_calls"] + imports * targeted_import["scandir_calls"] \
            + edits * targeted_edit["scandir_calls"] + checks * folder_check["scandir_calls"]
        entries = full_walks * full["entries_read"] + imports * targeted_import["entries_read"] \
            + edits * targeted_edit["entries_read"] + checks * folder_check["entries_read"]
        seconds = full_walks * full["seconds"] + imports * targeted_import["seconds"] \
            + edits * targeted_edit["seconds"] + checks * folder_check["seconds"]
        return {"full_walks": full_walks, "scandir_calls": scans, "entries_read": entries,
                "update_seconds": round(seconds, 1), "stat_calls": checks * args.artists}

    result = {
        "host": {"platform": platform.platform(), "python": platform.python_version(), "cpus": os.cpu_count()},
        "library": {"artist_folders": args.artists, "album_folders": args.artists * args.albums,
                    "files": args.artists * args.albums * args.tracks, "beets_items": len(items),
                    "built_in_seconds": round(built_in, 1)},
        "full_walk": full, "targeted_after_import": targeted_import, "targeted_after_metadata_edit": targeted_edit,
        "hourly_folder_check": folder_check, "page_loads": page_loads,
        "snapshot_file_bytes": snapshot_bytes, "state_file_bytes": state_bytes,
        "day_old_policy": day(args.old_walks, 0, 0, 0),
        "day_new_policy": day(1, args.imports, args.edits, 24),
    }
    text = json.dumps(result, indent=1)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
