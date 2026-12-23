# How embedded Beets (the real importer, no mocks) groups a folder layout into
# albums: an as-is import (no autotag, so no network) of one source folder.
# argv[1] is the layout: format_suffix_discs | plain_discs | sides_control.
# Prints one JSON line: {"albums": [{"album", "items": [[disc, track, title]]}],
# "imported_album_ids": [...]}.
import json, os, socket, sys, tempfile, wave
ROOT = os.environ["BWM_ROOT"]; sys.path.insert(0, ROOT); os.chdir(ROOT)
import mutagen.id3, mutagen.wave


def no_network(*a, **k):
    raise AssertionError("opened a real socket")


socket.socket.connect = socket.socket.connect_ex = no_network

LAYOUTS = {
    # (subfolder, disc, track, title)
    "format_suffix_discs": [("CD 01 [FLAC]", 1, 1, "One"), ("CD 01 [FLAC]", 1, 2, "Two"),
                            ("CD 02 [FLAC]", 2, 1, "Three"), ("CD 02 [FLAC]", 2, 2, "Four")],
    "plain_discs": [("CD 1", 1, 1, "One"), ("CD 1", 1, 2, "Two"), ("CD 2", 2, 1, "Three")],
    # Control: Beets merges only numbered disc/cd/vinyl/cassette folders, so
    # lettered sides stay two albums (proves the driver tells a merge from a
    # split).
    "sides_control": [("Side A", 1, 1, "One"), ("Side B", 2, 1, "Two")],
}


def wav(path, title, disc, track):
    with wave.open(path, "w") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(1000); w.writeframes(b"\0\0" * 1000 * 5)
    mw = mutagen.wave.WAVE(path); mw.add_tags()
    for f in (mutagen.id3.TIT2(encoding=3, text=[title]), mutagen.id3.TPE1(encoding=3, text=["Layout Artist"]),
              mutagen.id3.TPE2(encoding=3, text=["Layout Artist"]), mutagen.id3.TALB(encoding=3, text=["Layout Album"]),
              mutagen.id3.TRCK(encoding=3, text=[str(track)]), mutagen.id3.TPOS(encoding=3, text=[f"{disc}/2"])):
        mw.tags.add(f)
    mw.save()


td = tempfile.mkdtemp()
cfg, music, dl = (os.path.join(td, x) for x in ("config", "music", "downloads"))
for d in (cfg, music, dl):
    os.makedirs(d)
src = os.path.join(dl, "Layout Album")
for sub, disc, track, title in LAYOUTS[sys.argv[1]]:
    os.makedirs(os.path.join(src, sub), exist_ok=True)
    wav(os.path.join(src, sub, f"{track:02d}.wav"), title, disc, track)
with open(os.path.join(cfg, "config.yaml"), "w", encoding="utf-8") as f:
    f.write(f"directory: {music}\nlibrary: {cfg}/musiclibrary.blb\nplugins: []\n"
            f"webmanager:\n  import_roots: [{dl}]\n  allowed_roots: [{music}, {dl}]\n")
os.environ.update({"BEETSDIR": cfg, "HOME": td, "WEB_MANAGER_DATA_DIR": os.path.join(td, "wm"),
                   "MUSIC_ROOT": music, "DOWNLOADS_ROOT": dl})

from backend import beets_embedded
from backend.beets_adapter import BeetsAdapter
beets_embedded._separate_beets_address = lambda: ""
beets_embedded._beet_commands = lambda: []
a = BeetsAdapter()
# duplicate_action=keep: a split shows as two albums, not as a skipped duplicate.
res = a.run_import(paths=[src], autotag=False, copy=True, move=False, write=False, duplicate_action="keep")
albums = []
for al in a.get_albums():
    items = [i for i in a.get_items() if int(i.get("album_id") or 0) == int(al["id"])]
    albums.append({"album": al.get("album"),
                   "items": sorted([int(i.get("disc") or 0), int(i.get("track") or 0), i.get("title")] for i in items)})
print(json.dumps({"albums": albums, "imported_album_ids": res.get("imported_album_ids")}, ensure_ascii=False))
