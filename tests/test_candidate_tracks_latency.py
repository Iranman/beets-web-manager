"""Review-card track comparison latency (GET /api/candidates/<id>/tracks).

The comparison checks every edition of the Release Group. Each file left
unmatched by title was fingerprinted and looked up again for every edition,
and an unanswered lookup is never disk-cached, so a slow AcoustID/fpcalc made
the card spin for minutes. These pin one lookup per file per comparison and a
bounded interactive answer that says when it was cut short."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import backend.acoustid_service as acs
import backend.import_review_service as irs
from backend.provider_boundary import ProviderOutcome, ProviderResult

RGID = "2aa86160-6085-4d36-9c40-a6c17f51f5c0"
RELEASES = ["196a8c25-f7e8-4ef4-ba2f-d5c0555cc321",
            "2ed14e77-0b63-4895-882f-026eb1459d52",
            "4513f8b1-d8a7-4000-bf4d-93a11eb30718"]


def _tracklist(rel_id):
    return {"ok": True, "release_group": RGID, "release_title": "Album", "release_artist": "Artist",
            "tracks": [{"track": 1, "disc": 1, "title": "Opening Song", "title_norm": "opening song",
                        "mb_trackid": f"{rel_id[:8]}-0000-0000-0000-000000000001", "duration_ms": 0}]}


class CandidateTracksLatencyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.files = []
        for name in ("zzz unrelated one.mp3", "qqq unrelated two.mp3"):
            path = Path(tmp.name) / name
            path.write_bytes(b"x")
            self.files.append(str(path))
        self.lookups = []

        def lookup(path):
            self.lookups.append(path)
            return ProviderResult("acoustid", ProviderOutcome.UNAVAILABLE, data=[])

        candidates = [{"title": Path(p).stem, "path": p, "track": 0, "disc": 1} for p in self.files]
        for target, name, value in (
            (irs, "_candidate_track_local_candidates", lambda folder: [dict(c) for c in candidates]),
            (irs, "_fetch_mb_release_tracklist", lambda rel_id, log=None: _tracklist(rel_id)),
            (irs, "_mb_release_group_candidates", lambda rgid, log=None: [{"mb_albumid": r} for r in RELEASES]),
            (acs, "_album_item_abs_path", lambda raw: raw),
            (acs, "_acoustid_lookup_cached_outcome", lookup),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_each_file_is_looked_up_once_across_editions(self):
        payload = irs._candidate_track_comparison_payload(RELEASES[0], "", release_group_id=RGID)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["release_group_diagnostics"]["valid_release_count"], 3)
        # Perf guard: 2 files x 3 editions used to be 6 lookups.
        self.assertEqual(sorted(self.lookups), sorted(self.files))
        self.assertFalse(payload["partial"])

    def test_interactive_budget_stops_further_editions_and_says_so(self):
        payload = irs._candidate_track_comparison_payload(
            RELEASES[0], "", release_group_id=RGID, budget_seconds=1e-9)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["partial"])
        diagnostics = payload["release_group_diagnostics"]
        self.assertEqual(diagnostics["valid_release_count"], 1)
        self.assertEqual(diagnostics["unchecked_release_count"], 2)
        self.assertEqual(diagnostics["unchecked_fingerprint_count"], 2)
        self.assertEqual(self.lookups, [])
        # A skipped fingerprint is "not checked", never "no recording" (D5).
        self.assertEqual(payload["fingerprint_status_counts"], {"lookup_failed": 2})

    def test_route_passes_the_interactive_budget(self):
        seen = {}

        def compare(mb_albumid, folder, release_group_id="", budget_seconds=None):
            seen["budget"] = budget_seconds
            return {"ok": True}

        import app as APP
        import routes_import
        with mock.patch.dict("os.environ", {"BEETS_WEB_AUTH_DISABLED": "1"}), \
                mock.patch.object(routes_import, "_candidate_track_comparison_payload", compare):
            resp = APP.app.test_client().get(f"/api/candidates/{RELEASES[0]}/tracks?release_group_id={RGID}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(seen["budget"], irs.CANDIDATE_TRACKS_INTERACTIVE_BUDGET_SECONDS)


if __name__ == "__main__":
    unittest.main()
