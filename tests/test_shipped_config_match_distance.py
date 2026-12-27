"""A perfect MusicBrainz match is a Beets strong match under the shipped configs.

With two metadata sources loaded (musicbrainz + chroma, as both shipped configs
do), Beets 2.14 adds its data_source mismatch penalty to the album and to every
track of any candidate whose files carry no data_source, which is every new
download. That penalty alone put a perfect match at ~0.11, over
match.strong_rec_thresh (0.04), so Stage 1 of the batch import and
POST /api/import (beet import -q, quiet_fallback skip) never imported anything.
Both shipped configs set musicbrainz.data_source_mismatch_penalty: 0.0.

Each case runs in a fresh interpreter (Beets' config and plugin registry are
process-global) against a temporary BEETSDIR. Synthetic data, no network.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]

DRIVER = r'''
import json, sys
from beets import config, plugins
from beets.library import Item
from beets.autotag import AlbumInfo, TrackInfo
from beets.autotag.source import Source
from beets.autotag.distance import distance

config["plugins"] = ["musicbrainz", "chroma"]
config["musicbrainz"].set(json.loads(sys.argv[1]))
plugins.load_plugins()
tracks = [TrackInfo(title=f"Song {i}", track_id=f"t{i}", length=200.0 + i, index=i, medium=1,
                    medium_index=i, artist="Artist", data_source="MusicBrainz") for i in range(1, 11)]
album = AlbumInfo(tracks=tracks, album="Album", album_id="a1", artist="Artist", artist_id="ar",
                  data_source="MusicBrainz", year=2000)
items = [Item(title=f"Song {i}", artist="Artist", album="Album", albumartist="Artist", track=i,
              disc=1, length=200.0 + i, year=2000) for i in range(1, 11)]
d = distance(Source.from_items(items).data, album, list(zip(items, tracks)), 0)
print(json.dumps({"distance": d.distance, "keys": sorted(d.keys()),
                  "strong": config["match"]["strong_rec_thresh"].as_number()}))
'''


def _starter_config() -> dict:
    from backend import beets_embedded
    return yaml.safe_load(beets_embedded._STARTER_CONFIG_TEMPLATE.format(
        directory_line="directory: /music", library_line="library: /config/musiclibrary.blb"))


def _perfect_match(musicbrainz_section: dict) -> dict:
    with tempfile.TemporaryDirectory() as beetsdir:
        env = {**os.environ, "BEETSDIR": beetsdir}
        out = subprocess.run([sys.executable, "-c", DRIVER, json.dumps(musicbrainz_section)],
                             capture_output=True, text=True, env=env, cwd=ROOT, timeout=120)
    if out.returncode:
        raise AssertionError(out.stderr)
    return json.loads(out.stdout.strip().splitlines()[-1])


class ShippedConfigPerfectMatchTests(unittest.TestCase):
    def test_stock_penalty_blocks_a_perfect_match(self):
        # Control: without the setting the penalty alone exceeds the strong bar.
        r = _perfect_match({})
        self.assertGreater(r["distance"], r["strong"])
        self.assertEqual(r["keys"], ["data_source", "tracks"])

    def test_shipped_configs_make_a_perfect_match_strong(self):
        example = yaml.safe_load((ROOT / "config.yaml.example").read_text(encoding="utf-8"))
        for name, cfg in (("config.yaml.example", example), ("starter config", _starter_config())):
            with self.subTest(name):
                self.assertIn("chroma", str(cfg["plugins"]))
                penalty = cfg["musicbrainz"]["data_source_mismatch_penalty"]
                self.assertEqual(penalty, 0.0)
                r = _perfect_match({"data_source_mismatch_penalty": penalty})
                self.assertEqual(r["distance"], 0.0)
                self.assertEqual(r["keys"], [])


if __name__ == "__main__":
    unittest.main()
