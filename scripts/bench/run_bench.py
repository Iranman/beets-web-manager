"""Large-library benchmark against the real beets-web-manager image. Benchmark tool only.

    python scripts/bench/run_bench.py --tracks 5000 --image beets-web-manager:bench \
        --work /tmp/bwm-bench --out bench-5000.json

Builds a synthetic library (gen_library.py, inside the image, app stopped), starts
the image on it and measures what a user feels: library load, artist/album
browse, search and filter (p50/p95 over --samples requests) and bulk import
throughput (files/min for --import-files tagged files through POST /api/import).
A sampler records container CPU and memory (docker stats) and the app's RSS
(docker top) per phase.

Everything runs in throwaway folders under --work (deleted and recreated). The
app sits on an --internal Docker network: it cannot reach the internet. Beets'
MusicBrainz client is pointed at fake_musicbrainz.py on that network, which
answers for the import folders, so the import is a real import into the
library; every other provider fails fast as "unreachable". The numbers measure
Web Manager, not the internet. Never point --work at a real library.
"""
import argparse
import base64
import json
import os
import platform
import secrets
import shutil
import socket
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
# Unique per run, so a run never removes a container or network it did not create.
RUN_ID = f"{os.getpid()}-{secrets.token_hex(3)}"
NAME = f"bwm-bench-{RUN_ID}"
NET = f"bwm-bench-net-{RUN_ID}"
MB = f"bwm-bench-mb-{RUN_ID}"
PORT = 0  # --no-internal: a free loopback port, picked in main()
# --work is deleted and recreated only when it is empty or carries this marker
# (written by a previous run), so a mistyped path never deletes real files.
WORK_MARKER = ".bwm-bench-work"
USER, PASSWORD = "bench", "bench-synthetic-password-not-a-secret"
TERMINAL = {"success", "failed", "cancelled", "recovery_required"}


def sh(*cmd, check=True, timeout=None) -> str:
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if check and res.returncode:
        raise RuntimeError(f"{' '.join(cmd)} -> {res.returncode}: {res.stderr.strip()[-2000:]}")
    return res.stdout


def pct(values, q):
    """Nearest-rank percentile, in ms."""
    v = sorted(values)
    return round(v[min(len(v) - 1, max(0, round(q / 100 * len(v) + 0.5) - 1))] * 1000, 1)


class App:
    def __init__(self, base: str):
        self.base = base
        token = base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
        self.headers = {"Authorization": f"Basic {token}", "Origin": base, "Referer": base + "/"}

    def req(self, method, path, body=None, timeout=600):
        data = json.dumps(body).encode() if body is not None else None
        headers = dict(self.headers, **({"Content-Type": "application/json"} if data else {}))
        r = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        t = time.perf_counter()
        try:
            with urllib.request.urlopen(r, timeout=timeout) as resp:
                raw, status = resp.read(), resp.status
        except urllib.error.HTTPError as e:
            raw, status = e.read(), e.code
        elapsed = time.perf_counter() - t
        try:
            payload = json.loads(raw or b"null")
        except ValueError:
            payload = None
        return status, payload, len(raw), elapsed

    def get(self, path, **kw):
        return self.req("GET", path, **kw)

    def post(self, path, body=None, **kw):
        return self.req("POST", path, body if body is not None else {}, **kw)

    def wait_job(self, job_id, timeout):
        t = time.perf_counter()
        status = "unknown"
        while time.perf_counter() - t < timeout:
            code, job, _, _ = self.get(f"/api/jobs/{job_id}", timeout=60)
            status = (job or {}).get("status", f"http {code}")
            if status in TERMINAL:
                return status, time.perf_counter() - t
            time.sleep(0.5)
        return f"timeout ({status})", time.perf_counter() - t


class Sampler(threading.Thread):
    """Container CPU % and memory (docker stats), app RSS (docker top), tagged by phase."""

    def __init__(self):
        super().__init__(daemon=True)
        self.phase, self.rows, self.errors, self.stop = "boot", [], [], threading.Event()

    @staticmethod
    def _bytes(text):
        text = text.strip()
        for unit, mult in (("GiB", 2**30), ("MiB", 2**20), ("KiB", 2**10), ("GB", 1e9), ("MB", 1e6), ("kB", 1e3), ("B", 1)):
            if text.endswith(unit):
                return float(text[: -len(unit)]) * mult
        return 0.0

    def run(self):
        while not self.stop.is_set():
            try:
                cpu, mem = sh("docker", "stats", "--no-stream", "--format", "{{.CPUPerc}}|{{.MemUsage}}", NAME,
                              timeout=20).strip().split("|")
                rss = max((int(line.split()[1]) for line in sh("docker", "top", NAME, "-eo", "pid,rss,comm", timeout=20)
                           .splitlines()[1:] if "python" in line), default=0)
                self.rows.append((self.phase, float(cpu.rstrip("%") or 0), self._bytes(mem.split("/")[0]), rss * 1024))
            except (RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
                self.errors.append(str(exc)[:300])
            self.stop.wait(1.0)

    def summary(self):
        out = {}
        for phase in dict.fromkeys(r[0] for r in self.rows):
            rows = [r for r in self.rows if r[0] == phase]
            out[phase] = {"samples": len(rows), "cpu_mean_pct": round(statistics.mean(r[1] for r in rows), 1),
                          "cpu_peak_pct": round(max(r[1] for r in rows), 1),
                          "mem_peak_mb": round(max(r[2] for r in rows) / 2**20),
                          "rss_peak_mb": round(max(r[3] for r in rows) / 2**20)}
        return out


def hardware():
    info = {"os": platform.platform(), "python": platform.python_version(), "cpus": os.cpu_count(),
            "runner_image": f"{os.environ.get('ImageOS', '')} {os.environ.get('ImageVersion', '')}".strip()}
    try:
        cpu = [l for l in open("/proc/cpuinfo", encoding="utf-8") if l.startswith("model name")]
        info["cpu_model"] = cpu[0].split(":", 1)[1].strip() if cpu else ""
        mem = [l for l in open("/proc/meminfo", encoding="utf-8") if l.startswith("MemTotal")]
        info["mem_gb"] = round(int(mem[0].split()[1]) / 2**20, 1)
    except OSError:
        pass
    disk = shutil.disk_usage("/")
    info["disk_free_gb"] = round(disk.free / 1e9)
    return info


def setup(work: Path, image: str, tracks: int, import_files: int, internal: bool) -> dict:
    if work.exists():
        if any(work.iterdir()) and not (work / WORK_MARKER).is_file():
            sys.exit(f"refused: {work} is not empty and has no {WORK_MARKER} marker; "
                     "point --work at an empty or new folder")
        shutil.rmtree(work)
    work.mkdir(parents=True)
    (work / WORK_MARKER).write_text("bench work folder: deleted and recreated by run_bench.py\n", encoding="utf-8")
    dirs = {k: work / k for k in ("config", "music", "downloads", "data")}
    for d in dirs.values():
        d.mkdir(parents=True)
        d.chmod(0o777)
    # Beets' MusicBrainz client talks to fake_musicbrainz.py on the bench network.
    cfg = (ROOT / "config.yaml.example").read_text(encoding="utf-8").replace(
        "\nmusicbrainz:\n", f"\nmusicbrainz:\n    host: {MB}:8080\n    https: no\n    ratelimit: 100\n"
        # Untagged files carry no data_source, and with two metadata sources loaded
        # (musicbrainz, chroma) Beets adds a mismatch penalty that alone pushes a
        # perfect match (0.12) past the strong threshold (0.04), so `-q` skips it.
        # docs/PERFORMANCE.md lists this as a finding; the benchmark measures imports.
        "    data_source_mismatch_penalty: 0.0\n", 1)
    assert f"host: {MB}" in cfg
    (dirs["config"] / "config.yaml").write_text(cfg, encoding="utf-8")
    (dirs["data"] / ".setup_complete").write_text("bench\n", encoding="utf-8")
    mounts = [a for k, d in dirs.items() for a in ("-v", f"{d}:/{'web-manager-data' if k == 'data' else k}")]
    sh("docker", "network", "create", *(["--internal"] if internal else []), NET)
    t = time.perf_counter()
    out = sh("docker", "run", "--rm", "--network", "none", "-u", "1000:1000", "-e", "BEETSDIR=/config",
             "-v", f"{HERE}:/bench:ro", *mounts, "--entrypoint", "python", image, "/bench/gen_library.py",
             "--tracks", str(tracks), "--music", "/music", "--db", "/config/musiclibrary.blb",
             "--downloads", "/downloads", "--import-files", str(import_files))
    counts = json.loads(out.strip().splitlines()[-1])
    counts["generate_seconds"] = round(time.perf_counter() - t, 1)
    sh("docker", "run", "-d", "--name", MB, "--network", NET, "-u", "1000:1000", "-v", f"{HERE}:/bench:ro",
       "--entrypoint", "python", image, "/bench/fake_musicbrainz.py", "8080")
    net = ["--network", NET] + ([] if internal else ["-p", f"127.0.0.1:{PORT}:8337"])
    sh("docker", "run", "-d", "--name", NAME, *net, "-e", "PUID=1000", "-e", "PGID=1000",
       "-e", f"BEETS_WEB_USERNAME={USER}", "-e", f"BEETS_WEB_PASSWORD={PASSWORD}", "-e", "PROVIDER_MAX_ATTEMPTS=1",
       "-e", "PLAYLIST_AUTO_SYNC=0", *mounts, image)
    return counts


def base_url(internal: bool) -> str:
    if not internal:
        return f"http://127.0.0.1:{PORT}"
    ip = sh("docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", NAME).strip()
    return f"http://{ip}:8337"


def wait_healthy(app: App, timeout=600) -> float:
    t = time.perf_counter()
    while time.perf_counter() - t < timeout:
        try:
            code, body, _, _ = app.get("/api/health", timeout=10)
            if code == 200 and (body or {}).get("beets", {}).get("ok"):
                return time.perf_counter() - t
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(0.5)
    raise RuntimeError("app did not become healthy:\n" + sh("docker", "logs", "--tail", "80", NAME, check=False))


def sample(app: App, path: str, n: int) -> dict:
    times, status, size = [], None, 0
    for _ in range(n):
        status, _, size, el = app.get(path)
        times.append(el)
    return {"p50_ms": pct(times, 50), "p95_ms": pct(times, 95), "max_ms": round(max(times) * 1000, 1),
            "status": status, "bytes": size, "samples": n, "samples_ms": [round(t * 1000) for t in times]}


def reads(app: App, album_id: int, artist: str) -> dict:
    q = urllib.parse.quote
    return {
        "stats": "/api/stats",
        # What the Library page fetches on open, and again (with tracks) for a track search.
        "library_page_load": "/api/library?include_disk_only=1",
        "library_track_search": "/api/library?include_disk_only=1&include_tracks=1",
        "library_paged": "/api/library?limit=100&offset=0",
        "artists": "/api/artists",
        "albums_page": "/api/albums?limit=100",
        "album_tracks": f"/api/albums/{album_id}/tracks",
        "search": f"/api/search?q={q(artist)}&limit=100",
        "albums_filter": f"/api/albums?q={q(artist)}&limit=100",
        "review_queue": "/api/import/review-queue?limit=50",
    }


def run(args) -> dict:
    image = args.image
    result = {"tracks": args.tracks, "image": image, "hardware": hardware(),
              "revision": sh("docker", "image", "inspect", "-f",
                             "{{index .Config.Labels \"org.opencontainers.image.revision\"}}", image).strip()}
    result["library"] = setup(Path(args.work), image, args.tracks, args.import_files, args.internal)
    sampler = Sampler()
    sampler.start()
    app = App(base_url(args.internal))
    try:
        result["boot_to_healthy_s"] = round(wait_healthy(app), 1)
        sampler.phase = "first_load"
        _, body, size, el = app.get("/api/library?include_disk_only=1")
        result["first_library_load"] = {"ms": round(el * 1000, 1), "bytes": size}
        _, albums, _, _ = app.get("/api/albums?limit=5")
        rows = (albums or {}).get("albums") or (albums if isinstance(albums, list) else [])
        album_id = rows[0]["id"] if rows else 1
        artist = (rows[0].get("albumartist") or rows[0].get("artist") or "Glass") if rows else "Glass"

        sampler.phase = "reads"
        paths = reads(app, album_id, artist)
        result["endpoints"] = {name: sample(app, p, args.samples) for name, p in paths.items()}

        jobs = result["jobs"] = {}
        sampler.phase = "bulk_import"
        code, payload, _, _ = app.post("/api/import", {"path": "/downloads/bench-import"})
        jid = (payload or {}).get("job_id")
        if jid:
            status, secs = app.wait_job(jid, args.job_timeout)
            _, job, _, _ = app.get(f"/api/jobs/{jid}")
            jobs["bulk_import"] = {"seconds": round(secs, 1), "status": status, "files": args.import_files,
                                   "files_per_min": round(args.import_files / secs * 60),
                                   "result": (job or {}).get("result"), "log_tail": ((job or {}).get("log") or [])[-25:]}
        else:
            jobs["bulk_import"] = {"status": f"not started: http {code} {str(payload)[:200]}"}
        sampler.phase = "reads_after_import"
        result["endpoints_after_import"] = {n: sample(app, paths[n], args.samples) for n in ("library_page_load", "albums_page", "review_queue")}
    finally:
        sampler.stop.set()
        sampler.join(30)
        result["resources"] = sampler.summary()
        result["sampler_errors"] = sampler.errors[:5]
        result["container_log_tail"] = sh("docker", "logs", "--tail", "40", NAME, check=False)[-4000:]
        if not args.keep:
            sh("docker", "rm", "-f", NAME, MB, check=False)
            sh("docker", "network", "rm", NET, check=False)
        else:
            print(f"kept: containers {NAME} {MB}, network {NET}", file=sys.stderr)
    return result


def markdown(result: dict) -> str:
    lines = [f"### {result['tracks']:,} tracks ({result['library'].get('tracks', '?')} items, "
             f"{result['library'].get('albums', '?')} albums)", "",
             f"Runner: {result['hardware'].get('cpu_model', '?')}, {result['hardware'].get('cpus')} vCPU, "
             f"{result['hardware'].get('mem_gb', '?')} GB RAM, {result['hardware'].get('runner_image', '')}. "
             f"Image revision {result.get('revision', '')[:12]}.", "",
             f"Generate {result['library'].get('generate_seconds')} s; boot to healthy {result.get('boot_to_healthy_s')} s; "
             f"first Library page load (cold) {result.get('first_library_load', {}).get('ms')} ms "
             f"({result.get('first_library_load', {}).get('bytes', 0) / 1e6:.1f} MB).", "",
             "| Endpoint | p50 ms | p95 ms | bytes |", "|---|---:|---:|---:|"]
    for name, r in result.get("endpoints", {}).items():
        lines.append(f"| {name} | {r['p50_ms']} | {r['p95_ms']} | {r['bytes']:,} |")
    lines += ["", "| Job | seconds | status | note |", "|---|---:|---|---|"]
    for name, r in result.get("jobs", {}).items():
        note = (f"{r['files_per_min']} files/min, {(r.get('result') or {}).get('albums_imported')} albums imported"
                if "files_per_min" in r else "")
        lines.append(f"| {name} | {r.get('seconds', '')} | {r.get('status')} | {note} |")
    for name, r in result.get("endpoints_after_import", {}).items():
        lines.append(f"| {name} after import | p50 {r['p50_ms']} / p95 {r['p95_ms']} ms | {r['status']} | |")
    lines += ["", "| Phase | CPU mean % | CPU peak % | container mem peak MB | app RSS peak MB |", "|---|---:|---:|---:|---:|"]
    for phase, r in result.get("resources", {}).items():
        lines.append(f"| {phase} | {r['cpu_mean_pct']} | {r['cpu_peak_pct']} | {r['mem_peak_mb']} | {r['rss_peak_mb']} |")
    return "\n".join(lines) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--tracks", type=int, required=True)
    ap.add_argument("--image", default="beets-web-manager:ci")
    ap.add_argument("--work", required=True, help="throwaway folder; deleted and recreated (refused when it is not empty and has no marker)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--samples", type=int, default=20)
    ap.add_argument("--import-files", type=int, default=300)
    ap.add_argument("--job-timeout", type=float, default=1800)
    ap.add_argument("--no-internal", dest="internal", action="store_false",
                    help="publish on a free 127.0.0.1 port instead of an internal network (Docker Desktop)")
    ap.add_argument("--keep", action="store_true", help="leave the container running")
    args = ap.parse_args()
    if not args.internal:
        global PORT
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            PORT = probe.getsockname()[1]
    result = run(args)
    Path(args.out).write_text(json.dumps(result, indent=2), encoding="utf-8")
    md = markdown(result)
    Path(args.out).with_suffix(".md").write_text(md, encoding="utf-8")
    print(md)
    imp = result.get("jobs", {}).get("bulk_import", {})
    if imp.get("status") != "success" or not (imp.get("result") or {}).get("albums_imported"):
        sys.exit("bulk import did not import: see log_tail in the JSON")


if __name__ == "__main__":
    main()
