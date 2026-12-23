"""cover_art_url is reported only for art the release-art cache holds, so Jobs,
the Now Working bar and Submissions never request an uncached
/api/release-art-cache URL (each was a 404). Synthetic data only; no provider
is called."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tests.test_import_batch_phase_b as pb

RG = "37cb4a72-9766-4f32-96a9-33086b552356"
CACHED = "47cb4a72-9766-4f32-96a9-33086b552356"
PNG = bytes.fromhex("89504e470d0a1a0a") + bytes(16)


def setUpModule():
    pb.setUpModule()
    os.environ["BEETS_WEB_AUTH_DISABLED"] = "1"
    global APP, artwork_service, routes_jobs
    import app as APP  # noqa: N811  (route modules load after app.py)
    import backend.artwork_service as artwork_service
    import routes_jobs


class _Job:
    def __init__(self, metadata):
        self.metadata = metadata

    def to_dict(self, include_log=False, include_result=True):
        return {"job_id": "j", "status": "running", "metadata": dict(self.metadata)}


class JobCoverArtUrlTests(unittest.TestCase):
    def setUp(self):
        routes_jobs._job_cover_cache.clear()
        self.addCleanup(routes_jobs._job_cover_cache.clear)

    def test_lookup_is_memoized_per_rgid_for_the_ttl(self):
        calls = []
        clock = [500.0]

        def info(m):
            calls.append(m)
            return {"url": f"/api/release-art-cache/{m}?v=1"}
        with mock.patch.object(routes_jobs, "_release_art_cache_info", side_effect=info), \
                mock.patch.object(routes_jobs.time, "monotonic", side_effect=lambda: clock[0]):
            for _ in range(3):  # three polls of one job
                row = routes_jobs._present_job_row(_Job({"mb_releasegroupid": CACHED}))
            self.assertEqual((calls, row["cover_art_url"]), ([CACHED], f"/api/release-art-cache/{CACHED}?v=1"))
            clock[0] += routes_jobs._JOB_COVER_TTL_SECONDS + 1
            routes_jobs._present_job_row(_Job({"mb_releasegroupid": CACHED}))
            self.assertEqual(calls, [CACHED, CACHED])

    def test_cover_art_url_only_for_cached_art(self):
        cache = {CACHED: {"url": f"/api/release-art-cache/{CACHED}?v=1"}}
        with mock.patch.object(routes_jobs, "_release_art_cache_info", side_effect=lambda m: cache.get(m, {})):
            cached = routes_jobs._present_job_row(_Job({"type": "download-import", "mb_releasegroupid": CACHED.upper()}))
            uncached = routes_jobs._present_job_row(_Job({"type": "download-import", "mb_releasegroupid": RG}))
            plain = routes_jobs._present_job_row(_Job({"type": "scan"}))
        self.assertEqual(cached["cover_art_url"], f"/api/release-art-cache/{CACHED}?v=1")
        self.assertNotIn("cover_art_url", uncached)
        self.assertNotIn("cover_art_url", plain)


class RealCacheLookupTests(unittest.TestCase):
    """Unmocked _release_art_cache_info over a temporary RELEASE_ART_CACHE_DIR."""

    def setUp(self):
        routes_jobs._job_cover_cache.clear()
        self.addCleanup(routes_jobs._job_cover_cache.clear)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cache = Path(tmp.name) / "release-art"
        cache.mkdir()
        (cache / f"{CACHED}.png").write_bytes(PNG)
        (cache / f"{CACHED}.json").write_text(json.dumps(
            {"mbid": CACHED, "image_file": f"{CACHED}.png", "mime": "image/png"}), encoding="utf-8")
        # A recorded "no art found" miss, still inside its negative TTL.
        (cache / f"{RG}.json").write_text(json.dumps({"miss": True, "cached_at": 9e12}), encoding="utf-8")
        patcher = mock.patch.object(artwork_service, "RELEASE_ART_CACHE_DIR", cache)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_image_evicted_between_is_file_and_stat_is_no_entry(self):
        real_stat = Path.stat

        def racing_stat(path, *a, **kw):
            if racing_stat.armed and path.name == f"{CACHED}.png":
                racing_stat.armed = False  # once; exists() also stats on Python 3.13
                raise FileNotFoundError(path)
            return real_stat(path, *a, **kw)
        racing_stat.armed = False
        real_is_file = Path.is_file

        def is_file_then_evict(path):
            ok = real_is_file(path)
            if path.name == f"{CACHED}.png":
                racing_stat.armed = True  # evicted right after the existence check
            return ok
        with mock.patch.object(Path, "is_file", is_file_then_evict), mock.patch.object(Path, "stat", racing_stat):
            self.assertEqual(artwork_service._release_art_cache_info(CACHED), {})
            self.assertNotIn("cover_art_url", routes_jobs._present_job_row(_Job({"mb_releasegroupid": CACHED})))

    def test_job_rows(self):
        cached = routes_jobs._present_job_row(_Job({"mb_releasegroupid": CACHED}))
        self.assertRegex(cached["cover_art_url"], rf"^/api/release-art-cache/{CACHED}[?]v=[0-9]+$")
        for meta in ({"mb_releasegroupid": RG},  # cached miss
                     {"mb_releasegroupid": "57cb4a72-9766-4f32-96a9-33086b552356"},  # never looked up
                     {"mb_releasegroupid": "../../etc/passwd"},
                     {}):
            self.assertNotIn("cover_art_url", routes_jobs._present_job_row(_Job(meta)), meta)

    def test_review_queue_rows_and_the_reported_url_serves(self):
        items = [{"path": f"/downloads/{rg}", "folder_name": rg, "added_at": n,
                  "suggestion": {"album": rg, "mb_releasegroupid": rg}, "evidence": {}}
                 for n, rg in enumerate((RG, CACHED))]
        client = APP.app.test_client()
        with mock.patch("routes_import._load_pending_reviews", return_value=items), \
                mock.patch("routes_import._import_skipped_items", return_value=[]), \
                mock.patch("routes_import._review_rows_for_stuck_recovery_carriers", return_value=([], False)):
            rows = {r["mb_releasegroupid"]: r for r in client.get("/api/import/review-queue").get_json()["items"]}
        self.assertNotIn("cover_art_url", rows[RG])
        res = client.get(rows[CACHED]["cover_art_url"])
        self.assertEqual((res.status_code, res.mimetype, res.data), (200, "image/png", PNG))
        res.close()


if __name__ == "__main__":
    unittest.main()
