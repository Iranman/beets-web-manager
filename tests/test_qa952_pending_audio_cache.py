"""QA #952: the pending-audio lookup cache must never serve a stale or
unauthorised file. Edge cases beyond the PR's own tests."""
import json
import os
import unittest
from unittest import mock

try:
    import test_review_pending_audio as _base
except ImportError:  # pragma: no cover
    from tests import test_review_pending_audio as _base

irs = _base.irs


class PendingAudioCacheEdgeTests(unittest.TestCase):
    setUp = _base.PendingAudioRouteTests.setUp
    tearDown = _base.PendingAudioRouteTests.tearDown
    _write_audio = _base.PendingAudioRouteTests._write_audio
    _write_pending = _base.PendingAudioRouteTests._write_pending
    _make_symlink = _base.PendingAudioRouteTests._make_symlink
    _get = _base.PendingAudioRouteTests._get
    _album = _base.PendingAudioRouteTests._album

    def _bump_mtime(self, path):
        st = os.stat(path)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

    def test_switching_tracks_in_one_review(self):
        _folder, rid = self._album()
        for track, body in ((0, b"FIRST-0123456789"), (1, b"SECOND-abcdefghij"),
                            (0, b"FIRST-0123456789"), (1, b"SECOND-abcdefghij")):
            self.assertEqual(self._get(rid, track).get_data(), body)

    def test_two_reviews_do_not_share_entries(self):
        a = self.downloads / "A"
        b = self.downloads / "B"
        (a).mkdir(); (b).mkdir()
        (a / "01.flac").write_bytes(b"AAA")
        (b / "01.flac").write_bytes(b"BBB")
        rows = [{"path": str(p), "folder_name": p.name, "review_item_id": f"pending:{p}",
                 "suggestion": {}, "added_at": 1} for p in (a, b)]
        self.pending_file.write_text(json.dumps(rows), encoding="utf-8")
        for _ in range(2):
            self.assertEqual(self._get(f"pending:{a}", 0).get_data(), b"AAA")
            self.assertEqual(self._get(f"pending:{b}", 0).get_data(), b"BBB")

    def test_transient_walk_failure_is_not_cached(self):
        _folder, rid = self._album()
        with mock.patch.object(irs, "_candidate_track_local_candidates", return_value=[]):
            self.assertEqual(self._get(rid, 0).status_code, 404)
        self.assertEqual(self._get(rid, 0).get_data(), b"FIRST-0123456789")

    def test_transient_queue_read_failure_is_not_cached(self):
        _folder, rid = self._album()
        with mock.patch.object(irs, "_read_pending_snapshot", return_value=[]):
            self.assertEqual(self._get(rid, 0).status_code, 404)
        self.assertEqual(self._get(rid, 0).status_code, 200)

    def test_cached_file_swapped_for_symlink_is_refused(self):
        folder, rid = self._album()
        secret = self.outside / "secret.flac"
        secret.write_bytes(b"OUTSIDE")
        target = folder / "01 First.flac"
        # Hold the folder signature still so the cached path is reused.
        with mock.patch.object(irs, "_pending_audio_dir_sig", return_value=("held",)):
            irs._pending_audio_cache.clear()
            self.assertEqual(self._get(rid, 0).status_code, 200)
            target.unlink()
            self._make_symlink(target, secret)
            resp = self._get(rid, 0)
        self.assertEqual(resp.status_code, 404)
        self.assertNotIn(b"OUTSIDE", resp.get_data())

    def test_row_moved_to_library_root_is_refused_even_when_cached(self):
        _folder, rid = self._album()
        self.assertEqual(self._get(rid, 0).status_code, 200)
        # Downloads root no longer approved: cached entry must not bypass it.
        with mock.patch.object(irs, "_import_review_cleanup_roots", return_value=[self.outside]):
            self.assertEqual(self._get(rid, 0).status_code, 404)

    def test_disc_subfolder_rename_within_ttl(self):
        """Documents the ponytail ceiling: a rename inside a disc subfolder is
        not seen by the top-folder signature; the stale path must fail closed
        (404), never serve another file, and recover after the TTL."""
        folder = self.downloads / "Box"
        (folder / "CD1").mkdir(parents=True)
        (folder / "CD1" / "01 A.flac").write_bytes(b"DISC1-A")
        rid = self._write_pending(folder)
        self.assertEqual(self._get(rid, 0).get_data(), b"DISC1-A")
        os.rename(folder / "CD1" / "01 A.flac", folder / "CD1" / "01 A2.flac")
        self.assertEqual(self._get(rid, 0).status_code, 404)
        with mock.patch.object(irs.time, "monotonic",
                               return_value=irs.time.monotonic() + irs._PENDING_AUDIO_CACHE_TTL + 1):
            self.assertEqual(self._get(rid, 0).get_data(), b"DISC1-A")


if __name__ == "__main__":
    unittest.main()
