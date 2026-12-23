"""GET /api/jobs reports cover_art_url only for art the release-art cache holds,
so Jobs and the Now Working bar never request uncached /api/release-art-cache
URLs (each was a 404). Synthetic jobs only; no provider is called."""
import os
import unittest
from unittest import mock

import tests.test_import_batch_phase_b as pb

RG = "37cb4a72-9766-4f32-96a9-33086b552356"
CACHED = "47cb4a72-9766-4f32-96a9-33086b552356"


def setUpModule():
    pb.setUpModule()
    os.environ["BEETS_WEB_AUTH_DISABLED"] = "1"
    global routes_jobs
    import app  # noqa: F401  (route modules load after app.py)
    import routes_jobs


class _Job:
    def __init__(self, metadata):
        self.metadata = metadata

    def to_dict(self, include_log=False, include_result=True):
        return {"job_id": "j", "status": "running", "metadata": dict(self.metadata)}


class JobCoverArtUrlTests(unittest.TestCase):
    def test_cover_art_url_only_for_cached_art(self):
        cache = {CACHED: {"url": f"/api/release-art-cache/{CACHED}?v=1"}}
        with mock.patch.object(routes_jobs, "_release_art_cache_info", side_effect=lambda m: cache.get(m, {})):
            cached = routes_jobs._present_job_row(_Job({"type": "download-import", "mb_releasegroupid": CACHED.upper()}))
            uncached = routes_jobs._present_job_row(_Job({"type": "download-import", "mb_releasegroupid": RG}))
            plain = routes_jobs._present_job_row(_Job({"type": "scan"}))
        self.assertEqual(cached["cover_art_url"], f"/api/release-art-cache/{CACHED}?v=1")
        self.assertNotIn("cover_art_url", uncached)
        self.assertNotIn("cover_art_url", plain)


if __name__ == "__main__":
    unittest.main()
