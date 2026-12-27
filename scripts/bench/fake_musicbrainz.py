"""Offline stand-in for the MusicBrainz web service, for the benchmark only.

    python fake_musicbrainz.py [port]

Answers Beets' release search and lookups (/ws/2/release...) with one release per
gen_library.py import folder ("Bench Import Album NNN", 12 one-second tracks), so
the bulk-import benchmark measures real imports into the library without
touching musicbrainz.org. Every other path gets an empty result.
"""
import json
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

TRACKS = 12


def _id(kind: int, n: int, t: int = 0) -> str:
    return f"{kind:08x}-{t:04x}-4000-8000-{n:012d}"


def release(n: int) -> dict:
    artist = {"id": _id(3, n), "name": f"Bench Import Artist {n:03d}", "sort-name": f"Bench Import Artist {n:03d}",
              "disambiguation": "", "aliases": [], "type": "Group"}
    credit = [{"name": artist["name"], "joinphrase": "", "artist": artist}]
    title = f"Bench Import Album {n:03d}"

    def track(t: int) -> dict:
        rec = {"id": _id(4, n, t), "title": f"Import Track {t}", "length": 1000, "disambiguation": "", "aliases": [],
               "artist-credit": credit, "isrcs": [], "relations": [], "video": False, "first-release-date": "2020-01-01"}
        return {"id": _id(5, n, t), "position": t, "number": str(t), "title": rec["title"], "length": 1000,
                "artist-credit": credit, "recording": rec}

    group = {"id": _id(2, n), "title": title, "primary-type": "Album", "secondary-types": [], "disambiguation": "",
             "first-release-date": "2020-01-01", "artist-credit": credit, "aliases": [], "genres": [], "tags": []}
    return {"id": _id(1, n), "title": title, "status": "Official", "date": "2020-01-01", "country": "XW",
            "artist-credit": credit, "asin": None, "barcode": None, "disambiguation": "", "packaging": None,
            "quality": "normal", "aliases": [], "label-info": [], "relations": [], "genres": [], "tags": [],
            "release-events": [{"date": "2020-01-01", "area": None}],
            "text-representation": {"language": "eng", "script": "Latn"}, "release-group": group,
            "media": [{"position": 1, "track-count": TRACKS, "format": "Digital Media", "title": "",
                       "tracks": [track(t) for t in range(1, TRACKS + 1)]}]}


def answer(path: str, query: str) -> dict:
    path = unquote(path).rstrip("/")
    if path.endswith("/release"):
        m = re.search(r"album (\d+)", query)
        return {"releases": [dict(release(int(m.group(1))), score=100)] if m else [], "count": 1 if m else 0}
    m = re.search(r"/release/[0-9a-f]{8}-[0-9a-f]{4}-4000-8000-(\d{12})$", path)
    if m:
        return release(int(m.group(1)))
    m = re.search(r"/release-group/[0-9a-f]{8}-[0-9a-f]{4}-4000-8000-(\d{12})$", path)
    if m:
        rel = release(int(m.group(1)))
        return dict(rel["release-group"], releases=[rel])
    return {"count": 0, "releases": [], "release-groups": [], "recordings": [], "artists": []}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlsplit(self.path)
        body = json.dumps(answer(url.path, " ".join(parse_qs(url.query).get("query", [""])))).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    assert answer("/ws/2/release", "release:(bench import album 007)")["releases"][0]["title"] == "Bench Import Album 007"
    assert answer(f"/ws/2/release/{_id(1, 7)}", "")["id"] == _id(1, 7)
    ThreadingHTTPServer(("0.0.0.0", int(sys.argv[1]) if len(sys.argv) > 1 else 8080), Handler).serve_forever()
