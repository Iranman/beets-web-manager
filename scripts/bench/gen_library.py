"""Synthetic large library for the performance benchmarks. Benchmark tool only.

    python scripts/bench/gen_library.py --tracks 50000 --music /music \
        --db /config/musiclibrary.blb --downloads /downloads [--import-files 300] [--seed 1]

Runs inside the beets-web-manager image while the app is stopped (Beets holds a
library lock while the app runs). Every track is a real Beets item written
through Beets' own Library API (``Library.add_album`` / ``Library.add``), never
sqlite3. Never point it at a real library: it refuses a database that exists.

Audio: each library file is a copy of one tiny real FLAC (0.1 s, mono, 8 kHz,
about 10 KB with FLAC's default padding) made with ffmpeg, plus 8 unique trailing
bytes so no two files hash alike. Anything that opens a file gets real
audio, at about 1.2 GB for 100k tracks. The database rows carry the metadata;
the copies' own tags are not rewritten (that would cost one mutagen write per
file and the benchmarks never compare file tags with the database). Import
files are separate ffmpeg encodes (1 s, stereo, 44.1 kHz, which the default
Music Format Preferences accept) with real tags, because the importer reads them.

Shape, deterministic for a given --seed:
  * about 12 tracks per album, about 4 albums per artist;
  * 10% of albums have two discs, 5% are Various Artists compilations;
  * 3% of tracks are singletons (no album);
  * 5% of albums have no MusicBrainz IDs (Missing IDs);
  * 2% of albums are duplicated: same release group in a second folder;
  * 2% of tracks have no file on disk (missing files).
"""
import argparse
import json
import os
import random
import subprocess
import sys
import time
import uuid
from pathlib import Path

TRACKS_PER_ALBUM = 12
ALBUMS_PER_ARTIST = 4
WORDS = ("Glass Static Paper Night Velvet Signal Copper River Hollow Neon Quiet Ember Silver Atlas Echo Lantern "
         "Harbor Winter Orbit Cinder Marble Violet Thunder Meadow Prism Canyon Falcon Drift Ivory Saffron").split()


def _uuid(rng: random.Random) -> str:
    return str(uuid.UUID(int=rng.getrandbits(128), version=4))


def _name(rng: random.Random, n: int) -> str:
    return " ".join(rng.choice(WORDS) for _ in range(n))


def _flac(path: Path, tags: dict | None = None, duration: str = "0.1", rate: int = 8000, channels: int = 1) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = [a for k, v in (tags or {}).items() for a in ("-metadata", f"{k}={v}")]
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    f"sine=frequency=440:sample_rate={rate}:duration={duration}", "-ac", str(channels), "-c:a", "flac",
                    *meta, str(path)], check=True)


def plan(tracks: int, seed: int) -> list[dict]:
    """The albums (and the singleton pseudo-album) to create, without touching disk."""
    rng = random.Random(seed)
    singles = round(tracks * 0.03)
    album_tracks = tracks - singles
    n_albums = max(1, album_tracks // TRACKS_PER_ALBUM)
    n_artists = max(1, n_albums // ALBUMS_PER_ARTIST)
    artists = [(f"{_name(rng, 2)} {i:05d}", _uuid(rng)) for i in range(n_artists)]
    albums, left = [], album_tracks
    for a in range(n_albums):
        count = left if a == n_albums - 1 else TRACKS_PER_ALBUM
        left -= count
        comp = rng.random() < 0.05
        artist, artist_id = ("Various Artists", "89ad4ac3-39f7-470e-963a-56509c546377") if comp else artists[a % n_artists]
        no_ids = rng.random() < 0.05
        albums.append({
            "albumartist": artist, "mb_albumartistid": "" if no_ids else artist_id, "comp": comp,
            "album": f"{_name(rng, 3)} {a:06d}", "year": 1960 + a % 65,
            "mb_releasegroupid": "" if no_ids else _uuid(rng), "mb_albumid": "" if no_ids else _uuid(rng),
            "discs": 2 if count >= 4 and rng.random() < 0.10 else 1, "tracks": count,
            "duplicate": rng.random() < 0.02 and count > 0,
            "track_artists": [artists[rng.randrange(n_artists)] for _ in range(count)] if comp else None,
        })
    albums.append({"singletons": singles, "artists": [artists[rng.randrange(n_artists)] for _ in range(singles)]})
    return albums


def build(tracks: int, music: Path, db: Path, downloads: Path, import_files: int, seed: int) -> dict:
    if db.exists():
        sys.exit(f"refused: {db} already exists; the generator only creates new synthetic libraries")
    from beets.library import Album, Item, Library  # noqa: F401  (Album: the add_album return type)

    started = time.monotonic()
    template = music / ".bench-template.flac"
    _flac(template)
    template_bytes = template.read_bytes()
    rng = random.Random(seed + 1)
    counts = {"tracks": 0, "albums": 0, "singletons": 0, "missing_files": 0, "duplicate_albums": 0,
              "multi_disc_albums": 0, "compilations": 0, "albums_without_ids": 0}

    def item(fields: dict, path: Path) -> "Item":
        if rng.random() < 0.02:
            counts["missing_files"] += 1
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            # Unique trailing bytes: no two library files hash alike (decoders ignore them).
            path.write_bytes(template_bytes + counts["tracks"].to_bytes(8, "little"))
        counts["tracks"] += 1
        return Item(path=os.fsencode(str(path)), format="FLAC", bitrate=64000, samplerate=8000, channels=1,
                    bitdepth=16, length=float(rng.randint(120, 420)), **fields)

    lib = Library(str(db), directory=str(music))
    try:
        with lib.transaction():
            for spec in plan(tracks, seed):
                if "singletons" in spec:
                    for i, (artist, artist_id) in enumerate(spec["artists"]):
                        title = f"Single {i:06d}"
                        lib.add(item({"artist": artist, "title": title, "mb_artistid": artist_id,
                                      "mb_trackid": _uuid(rng), "year": 2000 + i % 25},
                                     music / "Non-Album" / artist / f"{title}.flac"))
                        counts["singletons"] += 1
                    continue
                copies = 2 if spec["duplicate"] else 1
                for copy in range(copies):
                    folder = music / spec["albumartist"] / (spec["album"] + (f" ({copy + 1})" if copy else ""))
                    per_disc = -(-spec["tracks"] // spec["discs"])
                    items = []
                    for n in range(spec["tracks"]):
                        disc, track = n // per_disc + 1, n % per_disc + 1
                        artist, artist_id = (spec["track_artists"][n] if spec["comp"]
                                             else (spec["albumartist"], spec["mb_albumartistid"]))
                        title = f"Track {n + 1:02d} {spec['album'][:12]}"
                        sub = folder / f"Disc {disc}" if spec["discs"] > 1 else folder
                        items.append(item({
                            "artist": artist, "albumartist": spec["albumartist"], "album": spec["album"],
                            "title": title, "track": track, "tracktotal": per_disc, "disc": disc,
                            "disctotal": spec["discs"], "year": spec["year"], "comp": spec["comp"],
                            "mb_albumid": spec["mb_albumid"], "mb_releasegroupid": spec["mb_releasegroupid"],
                            "mb_albumartistid": spec["mb_albumartistid"], "mb_artistid": artist_id if spec["mb_albumid"] else "",
                            "mb_trackid": _uuid(rng) if spec["mb_albumid"] else "",
                        }, sub / f"{track:02d} {title}.flac"))
                    album = lib.add_album(items)
                    album.update({k: spec[k] for k in ("year", "comp", "mb_albumid", "mb_releasegroupid")})
                    album.store()
                    counts["albums"] += 1
                    counts["duplicate_albums"] += copy
                    counts["multi_disc_albums"] += spec["discs"] > 1
                    counts["compilations"] += spec["comp"]
                    counts["albums_without_ids"] += not spec["mb_albumid"]
    finally:
        lib._close()
    template.unlink()

    # Import source: real, tagged files the importer has to read (12 per folder).
    for i in range(import_files):
        a, n = divmod(i, TRACKS_PER_ALBUM)
        artist, album = f"Bench Import Artist {a:03d}", f"Bench Import Album {a:03d}"
        _flac(downloads / "bench-import" / f"{artist} - {album}" / f"{n + 1:02d} Import Track {n + 1}.flac",
              {"artist": artist, "album_artist": artist, "album": album, "title": f"Import Track {n + 1}",
               "track": n + 1, "date": "2020-01-01"}, duration="1", rate=44100, channels=2)
    counts["import_files"] = import_files
    counts["seconds"] = round(time.monotonic() - started, 1)
    return counts


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--tracks", type=int, required=True)
    ap.add_argument("--music", type=Path, required=True)
    ap.add_argument("--db", type=Path, required=True)
    ap.add_argument("--downloads", type=Path, required=True)
    ap.add_argument("--import-files", type=int, default=300)
    ap.add_argument("--seed", type=int, default=1)
    args = ap.parse_args()
    print(json.dumps(build(args.tracks, args.music, args.db, args.downloads, args.import_files, args.seed)))


if __name__ == "__main__":
    main()
