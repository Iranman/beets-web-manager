"""QA #953: the live-release exemption reaches the real completeness path.

_album_mb_completeness must pass the fetched release's secondary types to the
version-aware matcher, so local "(Live)" files own a live album's positions
while a studio release still lists them missing. Synthetic data only.
"""
import unittest
from unittest import mock

import backend.matching_service as ms

_REL = "11111111-1111-1111-1111-111111111111"


def _run(secondary_types):
    mb = {"ok": True, "release_group": "", "release_title": "Live Album",
          "release_group_secondary_types": list(secondary_types),
          "tracks": [{"disc": 1, "track": n, "title": t, "title_norm": ms._album_track_norm(t),
                      "mb_trackid": "", "duration_ms": 0}
                     for n, t in ((1, "Kryptonite"), (2, "Loser"))]}
    rows = [{"id": n, "title": f"{t} (Live)", "track": n, "disc": 1, "path": "",
             "mb_trackid": "", "length": 0} for n, t in ((1, "Kryptonite"), (2, "Loser"))]
    album = {"album": "Live Album", "albumartist": "A", "mb_albumid": _REL,
             "mb_releasegroupid": "", "year": 2000}
    with mock.patch.object(ms.composite_workflows, "get_album", return_value=album), \
            mock.patch.object(ms.composite_workflows, "find_all_items_by_album_id", return_value=rows), \
            mock.patch.object(ms, "_fetch_mb_release_tracklist", return_value=mb):
        return ms._album_mb_completeness(1)


class LiveReleaseWiringTests(unittest.TestCase):
    def test_live_release_files_own_positions(self):
        self.assertEqual(_run(["Live"])["missing_count"], 0)

    def test_studio_release_still_lists_live_files_missing(self):
        self.assertEqual(_run([])["missing_count"], 2)


if __name__ == "__main__":
    unittest.main()
