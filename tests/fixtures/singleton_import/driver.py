# Singleton import (beet import -s, Community C3) end to end in one fresh
# interpreter: the real embedded Beets, the real webmanager plugin and the real
# musicbrainz plugin, its HTTP served from synthetic recording responses below,
# and AcoustID answered by a stub of the one network call
# (acoustid_service.acoustid_lookup_outcome). Real sockets are blocked.
# Prints one JSON line with what happened on disk and in the library.
import json, os, socket, sys, tempfile, wave
ROOT = os.environ["BWM_ROOT"]; sys.path.insert(0, ROOT); os.chdir(ROOT)
import mutagen.id3, mutagen.wave
import requests, requests.adapters

ART = "aaaaaaaa-0000-4000-8000-000000000001"
REC = {  # recording id -> (title, seconds)
    "11111111-0000-4000-8000-000000000001": ("Lonely Song", 30),
    "11111111-0000-4000-8000-000000000002": ("Other Tune", 40),
    "11111111-0000-4000-8000-000000000003": ("Third Thing", 50),
    "11111111-0000-4000-8000-000000000004": ("Album Cut", 35),
    "11111111-0000-4000-8000-000000000006": ("Real Name", 45),
}
A, B, C, D, E, F = (f"11111111-0000-4000-8000-00000000000{n}" for n in range(1, 7))
LIB_RG = "22222222-0000-4000-8000-0000000000aa"
seen = []


def send(self, request, **kwargs):
    url = request.url.split("?")[0]
    seen.append(url)
    resp = requests.Response()
    resp.request, resp.url = request, request.url
    resp.headers["Content-Type"] = "application/json"
    rid = url.rsplit("/", 1)[-1]
    if "/ws/2/recording/" in url and rid in REC:
        title, secs = REC[rid]
        resp.status_code = 200
        resp._content = json.dumps({
            "id": rid, "title": title, "length": secs * 1000, "disambiguation": "", "video": False,
            "aliases": [], "isrcs": [], "relations": [],
            "artist-credit": [{"name": "Solo Artist", "joinphrase": "", "artist": {
                "id": ART, "name": "Solo Artist", "sort-name": "Artist, Solo", "disambiguation": "",
                "aliases": [], "type": "Person"}}]}).encode()
    else:
        resp.status_code = 404
        resp._content = b'{"error": "Not Found"}'
    return resp


requests.adapters.HTTPAdapter.send = send
_real_connect = socket.socket.connect


def no_network(sock, address, *a):
    # Loopback stays open: asyncio's self-pipe on Windows is a loopback pair.
    if isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1", "localhost"):
        return _real_connect(sock, address, *a)
    raise AssertionError("opened a real socket")


socket.socket.connect = no_network


def wav(path, title, seconds, artist="Solo Artist"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with wave.open(path, "w") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(1000); w.writeframes(b"\0\0" * 1000 * seconds)
    mw = mutagen.wave.WAVE(path); mw.add_tags()
    for f in (mutagen.id3.TIT2(encoding=3, text=[title]), mutagen.id3.TPE1(encoding=3, text=[artist])):
        mw.tags.add(f)
    mw.save()
    return path


td = tempfile.mkdtemp()
cfg, music, dl = (os.path.join(td, x) for x in ("config", "music", "downloads"))
for d in (cfg, music, dl):
    os.makedirs(d)
# A user's own singleton template, not Beets' default: Web Manager must follow it.
with open(os.path.join(cfg, "config.yaml"), "w", encoding="utf-8") as f:
    f.write(f"directory: {music}\nlibrary: {cfg}/musiclibrary.blb\nplugins: [musicbrainz]\n"
            "musicbrainz:\n  ratelimit: 100\n"
            "paths:\n  default: $albumartist/$album/$track $title\n  singleton: Loose Tracks/$artist/$title\n"
            f"webmanager:\n  import_roots: [{dl}]\n  allowed_roots: [{music}, {dl}]\n")
os.environ.update({"BEETSDIR": cfg, "HOME": td, "WEB_MANAGER_DATA_DIR": os.path.join(td, "wm"),
                   "MUSIC_ROOT": music, "DOWNLOADS_ROOT": dl, "METADATA_CACHE_DIR": os.path.join(td, "cache")})
os.makedirs(os.environ["WEB_MANAGER_DATA_DIR"])

from backend import beets_embedded
beets_embedded._separate_beets_address = lambda: ""
beets_embedded._beet_commands = lambda: []
from backend import acoustid_service, singleton_import_service as sis
from backend.provider_boundary import ProviderOutcome, ProviderResult
from backend.app_runtime import transactions
from backend.beets_adapter import BeetsAdapter
from backend.pending_review_store import _load_pending_reviews
import helpers_mb
helpers_mb.mb_recording_disambiguation = lambda rid: ""

# AcoustID: file name -> [(recording id, title, release group ids)]
FP = {}


def fake_lookup(path):
    hits = [{"score": 97, "acoustid_id": "ac-" + rid[-4:], "mb_trackid": rid, "title": title,
             "artist": "Solo Artist", "mb_releasegroupids": rgs, "mb_releasegroupid": rgs[0] if len(rgs) == 1 else "",
             "sources": 10} for rid, title, rgs in FP.get(os.path.basename(path), [])]
    return ProviderResult("acoustid", ProviderOutcome.CONFIRMED if hits else ProviderOutcome.NO_RESULT, data=hits,
                          evidence={"duration": 30})


acoustid_service.acoustid_lookup_outcome = fake_lookup
a = BeetsAdapter()
lib = beets_embedded.engine().lib
out = {"status_ok": beets_embedded.status()["ok"]}

# A library album on LIB_RG (its own track), for the "belongs to an album" case.
from beets.library import Item
held = wav(os.path.join(music, "Solo Artist", "Held Album", "01 Opener.wav"), "Opener", 20)
it = Item(path=held.encode(), title="Opener", artist="Solo Artist", albumartist="Solo Artist", album="Held Album",
          mb_trackid="33333333-0000-4000-8000-000000000001", track=1)
alb = lib.add_album([it])
alb.mb_releasegroupid = LIB_RG
alb.mb_albumid = "44444444-0000-4000-8000-000000000001"
alb.store()

src_one = os.path.join(dl, "one")
wav(os.path.join(src_one, "lonely.wav"), "Lonely Song", 30)
FP["lonely.wav"] = [(A, "Lonely Song", ["55555555-0000-4000-8000-000000000001"])]
mixed = os.path.join(dl, "mixed")
wav(os.path.join(mixed, "b.wav"), "Other Tune", 40)
wav(os.path.join(mixed, "c.wav"), "Third Thing", 50)
wav(os.path.join(mixed, "d.wav"), "Album Cut", 35)
wav(os.path.join(mixed, "e.wav"), "Mystery", 25)
FP["b.wav"] = [(B, "Other Tune", ["55555555-0000-4000-8000-000000000002"])]
FP["c.wav"] = [(C, "Third Thing", [])]
FP["d.wav"] = [(D, "Album Cut", ["55555555-0000-4000-8000-000000000004", LIB_RG])]
# e.wav: no AcoustID answer at all
badtag = os.path.join(dl, "badtag")
wav(os.path.join(badtag, "track01.wav"), "Track 01", 45)
FP["track01.wav"] = [(F, "Real Name", [])]


def run(path, **kw):
    log = []
    res = sis.run_singleton_import(path, log, **kw)
    return {"counts": res["counts"], "results": [{k: r.get(k) for k in (
        "path", "status", "reason_code", "item_id", "library_path", "transaction_id", "existing_item_id",
        "existing_album_id", "queued", "confirmed_fingerprint_primary")} for r in res["results"]]}


out["one"] = run(src_one)
out["mixed"] = run(mixed)
out["again"] = run(src_one)                       # duplicate recording
out["badtag_auto"] = run(badtag)                  # tags disagree with the fingerprint: Review
out["badtag_human"] = run(badtag, mb_trackid=F, human_confirmed=True)
out["albums"] = sorted((x["album"], x.get("mb_releasegroupid")) for x in a.get_albums())
out["items"] = sorted([{k: i.get(k) for k in ("title", "artist", "album_id", "mb_trackid", "mb_artistid", "path")}
                       for i in a.get_items()], key=lambda r: r["title"])
reviews = _load_pending_reviews(prune_resolved=False)
out["reviews"] = [{"path": r.get("path"), "missing_track_review": (r.get("suggestion") or {}).get("missing_track_review"),
                   "existing_album_ids": (r.get("suggestion") or {}).get("existing_album_ids"),
                   "attach": ((r.get("suggestion") or {}).get("singleton") or {}).get("attach"),
                   "singleton_review": (r.get("suggestion") or {}).get("singleton_review")} for r in reviews]

# Rollback the first import through the transaction store.
first = out["one"]["results"][0]
tx_id = first["transaction_id"]
out["tx_before"] = {k: transactions.get(tx_id).get(k) for k in ("status", "source")}
out["tx_family"] = (transactions.get(tx_id).get("metadata") or {}).get("mutation_family")
out["rollback_available"] = (transactions.get(tx_id).get("rollback") or {}).get("available")
rb = transactions.rollback(tx_id)
out["rollback"] = {"ok": rb.get("ok"), "status": rb.get("status")}
out["after_rollback_item"] = a.get_item(first["item_id"])
out["after_rollback_file"] = os.path.exists(first["library_path"])
out["source_left"] = os.path.exists(os.path.join(src_one, "lonely.wav"))
out["music_root"] = music
out["stats_after"] = a.get_stats()
out["requests"] = sorted(set(seen))
print(json.dumps(out, ensure_ascii=False, default=str))
