"""Read-only fingerprint evidence for untracked files
(untracked_recovery_service.fingerprint_evidence + its route): works without
a Recording ID tag, reports scores and sources, classifies against a release
tracklist, never treats a provider failure as "no match", refuses paths
outside the music root, and leaves the files byte-for-byte unchanged."""

import hashlib
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import app as app_module
import routes_cleanup
import backend.untracked_recovery_service as svc
from backend.provider_boundary import ProviderOutcome, ProviderResult

REL = "45347542-db98-422a-a307-ae95d5371f60"
RG = "ef4b6576-ac7c-4f72-bee6-e7a6b6cf019d"
REC1 = "00000000-0000-0000-0000-000000000001"
REC2 = "00000000-0000-0000-0000-000000000002"
OTHER = "00000000-0000-0000-0000-0000000000ff"


def _hit(rid, score=95.0, sources=12):
    return {"mb_trackid": rid, "score": score, "sources": sources, "weak_sources": False,
            "title": "t", "artist": "a", "mb_releasegroupids": [RG]}


def _stat(p):
    st = os.stat(p)
    return st.st_size, st.st_mtime_ns, hashlib.sha256(Path(p).read_bytes()).hexdigest()


class FingerprintEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "music"
        (self.root / "Artist" / "Album").mkdir(parents=True)
        self.f1 = self.root / "Artist" / "Album" / "01.flac"
        self.f2 = self.root / "Artist" / "Album" / "02.flac"
        for f in (self.f1, self.f2):
            f.write_bytes(os.urandom(256))
        self.outside = Path(self.tmp.name) / "secret.flac"
        self.outside.write_bytes(b"x")
        self.answers = {}
        self.asked = []
        self.mb = {"ok": True, "outcome": "confirmed", "release_group": RG, "release_title": "Album",
                   "release_artist": "Artist",
                   "tracks": [{"disc": 1, "track": 1, "mb_trackid": REC1, "title": "One"},
                              {"disc": 1, "track": 2, "mb_trackid": REC2, "title": "Two"}]}

    def tearDown(self):
        self.tmp.cleanup()

    def _deps(self, tags=None):
        def acoustid(path):
            self.asked.append(path)
            return self.answers.get(os.path.basename(path),
                                    ProviderResult("acoustid", ProviderOutcome.NO_RESULT, data=[]))
        return {"music_root": self.root, "mb_tracklist": lambda rel: self.mb, "acoustid": acoustid,
                "read_tags": lambda p: (tags or {}).get(os.path.basename(p), {"mb_trackid": ""})}

    def _run(self, paths, tags=None):
        return svc.fingerprint_evidence(REL, paths, deps=self._deps(tags))

    def test_untagged_file_confirmed_match_reports_score_sources_and_position(self):
        self.answers["01.flac"] = ProviderResult("acoustid", ProviderOutcome.CONFIRMED, data=[_hit(REC1)])
        res = self._run(["Artist/Album/01.flac"])
        self.assertTrue(res["ok"])
        row = res["files"][0]
        self.assertEqual(row["result"], "match")
        self.assertIsNone(row["tagged_recording_id"])
        self.assertEqual(row["confirmed"], {"mb_trackid": REC1, "score": 95.0, "sources": 12})
        self.assertEqual(row["position"], {"disc": 1, "track": 1, "title": "One"})
        self.assertTrue(row["acoustid"]["hits"][0]["on_release"])
        self.assertEqual((res["release_group_id"], res["counts"]), (RG, {"match": 1}))

    def test_different_recording_and_tag_conflict_surface(self):
        self.answers["01.flac"] = ProviderResult("acoustid", ProviderOutcome.CONFIRMED, data=[_hit(OTHER)])
        res = self._run([str(self.f1)], tags={"01.flac": {"mb_trackid": REC1}})
        row = res["files"][0]
        self.assertEqual(row["result"], "different_recording")
        self.assertEqual(row["confirmed"]["mb_trackid"], OTHER)
        self.assertNotIn("position", row)
        self.assertIn("conflict", row)

    def test_no_acoustid_result(self):
        res = self._run(["Artist/Album/02.flac"])
        self.assertEqual(res["files"][0]["result"], "no_result")

    def test_tied_recordings_are_inconclusive_not_a_match(self):
        self.answers["01.flac"] = ProviderResult("acoustid", ProviderOutcome.CONFIRMED,
                                                 data=[_hit(REC1, 95.0), _hit(OTHER, 94.5)])
        row = self._run(["Artist/Album/01.flac"])["files"][0]
        self.assertEqual(row["result"], "inconclusive")
        self.assertEqual([h["on_release"] for h in row["acoustid"]["hits"]], [True, False])

    def test_provider_down_and_rate_limited_are_reported_never_no_match(self):
        self.answers["01.flac"] = ProviderResult("acoustid", ProviderOutcome.UNAVAILABLE, data=[])
        self.answers["02.flac"] = ProviderResult("acoustid", ProviderOutcome.RATE_LIMITED, data=[])
        res = self._run(["Artist/Album/01.flac", "Artist/Album/02.flac"])
        self.assertEqual([r["result"] for r in res["files"]], ["unavailable", "rate_limited"])
        self.assertNotIn("no_result", res["counts"])

    def test_bad_data_is_inconclusive(self):
        self.answers["01.flac"] = ProviderResult("acoustid", ProviderOutcome.CONFIRMED,
                                                 data=["junk", {"score": "x"}, {"mb_trackid": "", "score": 99}])
        row = self._run(["Artist/Album/01.flac"])["files"][0]
        self.assertEqual(row["result"], "inconclusive")
        self.assertNotIn("confirmed", row)

    def test_musicbrainz_failure_fails_the_request(self):
        self.mb = {"ok": False, "outcome": "rate_limited", "tracks": []}
        res = self._run(["Artist/Album/01.flac"])
        self.assertEqual((res["ok"], res["code"]), (False, "musicbrainz_rate_limited"))
        self.assertEqual(self.asked, [])

    def test_path_escape_and_symlink_escape_refused_without_lookup(self):
        paths = ["../secret.flac", str(self.outside), "Artist/Album/missing.flac", "Artist/Album"]
        try:
            os.symlink(self.outside, self.root / "Artist" / "link.flac")
            paths.append("Artist/link.flac")
        except (OSError, NotImplementedError):
            pass  # no symlink privilege (Windows); Linux CI covers it
        res = self._run(paths)
        self.assertEqual({r["result"] for r in res["files"]}, {"refused"})
        self.assertEqual(self.asked, [])

    def test_nul_byte_path_refused_not_crash(self):
        res = self._run(["Artist/Album/01" + chr(0) + ".flac", "Artist/Album/02.flac"])
        self.assertEqual([r["result"] for r in res["files"]], ["refused", "no_result"])

    def test_cancel_stops_before_the_next_lookup(self):
        with self.assertRaises(RuntimeError):
            svc.fingerprint_evidence(REL, ["Artist/Album/01.flac"], deps=self._deps(), should_cancel=lambda: True)
        self.assertEqual(self.asked, [])

    def test_too_many_paths_refused(self):
        res = self._run(["a.flac"] * (svc.MAX_EVIDENCE_FILES + 1))
        self.assertEqual(res["code"], "bad_paths")

    def test_files_unchanged_with_the_real_lookup_path(self):
        """Real _acoustid_lookup_cached_outcome + read_identity_tags; only fpcalc+HTTP faked:
        the audio files keep size, mtime and hash; only the cache (outside the root) is written."""
        import backend.acoustid_service as aid
        before = [_stat(self.f1), _stat(self.f2)]
        cache = Path(self.tmp.name) / "cache"
        fake = ProviderResult("acoustid", ProviderOutcome.CONFIRMED, data=[_hit(REC2)], evidence={"duration": 200})
        deps = {"music_root": self.root, "mb_tracklist": lambda rel: self.mb,
                "acoustid": aid._acoustid_lookup_cached_outcome, "read_tags": svc.read_identity_tags}
        with mock.patch.object(aid, "_ACOUSTID_FILE_CACHE_DIR", cache), \
                mock.patch.object(aid, "acoustid_lookup_outcome", return_value=fake) as lookup:
            res = svc.fingerprint_evidence(REL, ["Artist/Album/01.flac", "Artist/Album/02.flac"], deps=deps)
            again = svc.fingerprint_evidence(REL, ["Artist/Album/02.flac"], deps=deps)
        self.assertEqual([r["result"] for r in res["files"]], ["match", "match"])
        self.assertTrue(again["files"][0]["acoustid"]["from_cache"])
        self.assertEqual(lookup.call_count, 2)
        self.assertEqual([_stat(self.f1), _stat(self.f2)], before)
        self.assertEqual(sorted(p.name for p in (self.root / "Artist" / "Album").iterdir()), ["01.flac", "02.flac"])


class FingerprintEvidenceRouteTests(unittest.TestCase):
    URL = "/api/library/untracked-recovery/fingerprint-evidence"

    def _post(self, json):
        with app_module.app.test_request_context(self.URL, method="POST", json=json):
            out = routes_cleanup.library_untracked_recovery_fingerprint_evidence()
        body, status = out if isinstance(out, tuple) else (out, 200)
        return status, body.get_json()

    def test_runs_as_a_read_only_job(self):
        result = {"ok": True, "counts": {"match": 1}, "files": []}
        with mock.patch.object(svc, "fingerprint_evidence", return_value=result) as run:
            status, body = self._post({"release_id": REL.upper(), "paths": ["A/B/01.flac"]})
            self.assertEqual(status, 202)
            job = routes_cleanup.jobs.get(body["job_id"])
            deadline = time.time() + 10
            while job.status == "running" and time.time() < deadline:
                time.sleep(0.01)
        self.assertEqual((job.status, job.result), ("success", result))
        self.assertEqual(run.call_args.args, (REL, ["A/B/01.flac"]))
        self.assertTrue(callable(run.call_args.kwargs["should_cancel"]))
        self.assertEqual((job.metadata["type"], job.metadata["mutating"]), ("untracked-fingerprint-evidence", False))

    def test_bad_input_refused(self):
        with mock.patch.object(svc, "fingerprint_evidence") as run:
            for payload in ({"release_id": "nope", "paths": ["a"]}, {"release_id": REL, "paths": "a"},
                            {"release_id": REL, "paths": []}, {"release_id": REL, "paths": [1]},
                            {"release_id": REL, "paths": ["a"] * (svc.MAX_EVIDENCE_FILES + 1)}):
                self.assertEqual(self._post(payload)[0], 400, payload)
        run.assert_not_called()

    def test_cross_site_post_refused_by_csrf_gate(self):
        client = app_module.app.test_client()
        with mock.patch.object(app_module, "_request_authorized", return_value=True), \
                mock.patch.object(app_module, "_security_auth_configured", return_value=True), \
                mock.patch.object(app_module, "_first_run_setup_required", return_value=False), \
                mock.patch.object(svc, "fingerprint_evidence") as run:
            resp = client.post(self.URL, json={"release_id": REL, "paths": ["a"]},
                               headers={"Origin": "https://evil.example"})
        self.assertEqual(resp.status_code, 403)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
