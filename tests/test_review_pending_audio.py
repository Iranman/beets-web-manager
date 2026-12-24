"""Review › listen to a pending (downloaded, not imported) file.

GET /api/import-review/pending-audio?id=<review id>&track=<source_index> takes
no path: the id must name a row already in the Pending Review store, the
folder is that row's stored path (a download root only, never the library),
and the file must be a regular audio file inside it. Range behaves like the
library stream (#914): 206, 416 with only Content-Range, and an unparsable
Range is ignored."""
import os
import sys
import unittest
import urllib.parse
from unittest import mock

try:
    import test_sec002_app_path_import_review_cleanup as _fixture
except ImportError:  # pragma: no cover
    from tests import test_sec002_app_path_import_review_cleanup as _fixture

import backend.import_review_service as irs
import routes_import

URL = "/api/import-review/pending-audio"


class PendingAudioRouteTests(unittest.TestCase):
    # The SEC-002 import-review fixture: temp music/downloads/outside roots
    # and a temp Pending Review store.
    setUp = _fixture.ImportReviewCleanupPathBoundaryTests.setUp
    tearDown = _fixture.ImportReviewCleanupPathBoundaryTests.tearDown
    _write_audio = _fixture.ImportReviewCleanupPathBoundaryTests._write_audio
    _write_pending = _fixture.ImportReviewCleanupPathBoundaryTests._write_pending
    _make_symlink = _fixture.ImportReviewCleanupPathBoundaryTests._make_symlink

    def _get(self, review_id, track, headers=None):
        qs = urllib.parse.urlencode({"id": review_id, "track": track})
        resp = self.client.get(f"{URL}?{qs}", headers=headers or {})
        resp.get_data()  # buffer, then release the file (Windows temp cleanup)
        resp.close()
        return resp

    def _album(self, where=None):
        folder = (where or self.downloads) / "Artist - Album"
        (folder / "02 Second.flac").parent.mkdir(parents=True, exist_ok=True)
        (folder / "01 First.flac").write_bytes(b"FIRST-0123456789")
        (folder / "02 Second.flac").write_bytes(b"SECOND-abcdefghij")
        return folder, self._write_pending(folder)

    def test_streams_the_indexed_file(self):
        _folder, rid = self._album()
        resp = self._get(rid, 1)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_data(), b"SECOND-abcdefghij")
        self.assertEqual(resp.headers.get("Accept-Ranges"), "bytes")
        self.assertEqual(resp.headers.get("Cache-Control"), "no-store")

    def test_range_206(self):
        _folder, rid = self._album()
        resp = self._get(rid, 0, {"Range": "bytes=0-4"})
        self.assertEqual(resp.status_code, 206)
        self.assertEqual(resp.get_data(), b"FIRST")
        self.assertEqual(resp.headers.get("Content-Range"), "bytes 0-4/16")

    def test_range_past_end_416_with_only_content_range(self):
        _folder, rid = self._album()
        resp = self._get(rid, 0, {"Range": "bytes=500-600"})
        self.assertEqual(resp.status_code, 416)
        self.assertEqual(resp.headers.get("Content-Range"), "bytes */16")
        self.assertIsNone(resp.headers.get("Content-Type"))
        self.assertEqual(resp.get_data(), b"")

    def test_unparsable_range_is_ignored(self):
        _folder, rid = self._album()
        resp = self._get(rid, 0, {"Range": "bytes=abc"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_data(), b"FIRST-0123456789")

    def test_index_out_of_range_negative_or_not_a_number(self):
        _folder, rid = self._album()
        for track in (2, -1, "x", ""):
            self.assertEqual(self._get(rid, track).status_code, 404, track)

    def test_id_not_in_store_is_refused(self):
        folder, _rid = self._album()
        other = self.downloads / "Not Queued"
        self._write_audio(other / "01.flac")
        self.assertEqual(self._get(f"pending:{other}", 0).status_code, 404)
        # Path spellings that resolve to the stored folder are not the id.
        self.assertEqual(self._get(f"pending:{folder}/", 0).status_code, 404)
        self.assertEqual(self._get(f"pending:{folder}/../{folder.name}", 0).status_code, 404)
        self.assertEqual(self._get(str(folder), 0).status_code, 404)
        self.assertEqual(self._get("recovery:abc", 0).status_code, 404)

    def test_library_folder_row_is_refused(self):
        _folder, rid = self._album(self.music)
        self.assertEqual(self._get(rid, 0).status_code, 404)

    def test_row_outside_every_root_is_refused(self):
        _folder, rid = self._album(self.outside)
        self.assertEqual(self._get(rid, 0).status_code, 404)

    def test_non_audio_file_is_never_served(self):
        folder = self.downloads / "Notes"
        self._write_audio(folder / "readme.txt")
        rid = self._write_pending(folder)
        self.assertEqual(self._get(rid, 0).status_code, 404)

    def test_symlinked_file_escaping_the_folder_is_refused(self):
        secret = self.outside / "secret.flac"
        secret.write_bytes(b"OUTSIDE")
        folder = self.downloads / "Linked"
        folder.mkdir()
        self._make_symlink(folder / "01.flac", secret)
        rid = self._write_pending(folder)
        resp = self._get(rid, 0)
        self.assertEqual(resp.status_code, 404)
        self.assertNotIn(b"OUTSIDE", resp.get_data())

    def test_symlinked_folder_escaping_the_root_is_refused(self):
        real = self.outside / "album"
        self._write_audio(real / "01.flac")
        link = self.downloads / "album-link"
        self._make_symlink(link, real, directory=True)
        rid = self._write_pending(link)
        self.assertEqual(self._get(rid, 0).status_code, 404)

    def test_single_file_row_plays_its_file(self):
        # #928 F2: a row whose source is one audio file; index 0 is that file.
        single = self.downloads / "Loose Single.flac"
        single.write_bytes(b"SINGLE-bytes")
        rid = self._write_pending(single)
        resp = self._get(rid, 0)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_data(), b"SINGLE-bytes")
        self.assertEqual(self._get(rid, 1).status_code, 404)
        self.assertEqual([c["path"] for c in irs._candidate_track_local_candidates(str(single))], [str(single)])

    def _after_check(self, act):
        """Run ``act(path)`` between the route's checks and its open (#928 F1)."""
        real = routes_import._pending_review_audio_file

        def checked_then(*args):
            found = real(*args)
            if found:
                act(found[0])
            return found
        p = mock.patch.object(routes_import, "_pending_review_audio_file", side_effect=checked_then)
        p.start()
        self.addCleanup(p.stop)

    def test_file_replaced_after_the_check_is_refused(self):
        _folder, rid = self._album()

        def replace(path):
            # Renamed aside, not unlinked: the old inode stays in use, so the
            # new file can never reuse it (ext4 often would) (#928 F6).
            path.rename(path.with_name(path.name + ".old"))
            path.write_bytes(b"SWAPPED-in")
        self._after_check(replace)
        resp = self._get(rid, 0)
        self.assertEqual(resp.status_code, 404)
        self.assertNotIn(b"SWAPPED", resp.get_data())

    def test_symlink_swapped_in_after_the_check_is_refused(self):
        secret = self.outside / "secret.flac"
        secret.write_bytes(b"OUTSIDE")
        _folder, rid = self._album()

        def swap(path):
            path.unlink()
            self._make_symlink(path, secret)
        self._after_check(swap)
        resp = self._get(rid, 0)
        self.assertEqual(resp.status_code, 404)
        self.assertNotIn(b"OUTSIDE", resp.get_data())

    def test_open_file_elsewhere_than_checked_is_refused(self):
        # Isolates the /proc/self/fd check on any OS: every other check passes
        # and only the kernel's answer for the open fd says "outside".
        _folder, rid = self._album()
        outside = str(self.outside / "01 First.flac")
        real_isdir, real_readlink = os.path.isdir, os.readlink
        isdir = lambda p: True if p == "/proc/self/fd" else real_isdir(p)
        readlink = lambda p, *a, **kw: (outside if str(p).startswith("/proc/self/fd/")
                                        else real_readlink(p, *a, **kw))
        with mock.patch.object(routes_import.os.path, "isdir", side_effect=isdir), \
                mock.patch.object(routes_import.os, "readlink", side_effect=readlink):
            resp = self._get(rid, 0)
            self.assertEqual(resp.status_code, 404)
            # Control: the same lookup naming the checked file still streams.
            readlink_ok = lambda p, *a, **kw: (str(self.downloads / "Artist - Album" / "01 First.flac")
                                               if str(p).startswith("/proc/self/fd/") else real_readlink(p, *a, **kw))
            with mock.patch.object(routes_import.os, "readlink", side_effect=readlink_ok):
                self.assertEqual(self._get(rid, 0).status_code, 200)

    @unittest.skipUnless(os.path.isdir("/proc/self/fd"), "needs /proc/self/fd")
    def test_ancestor_swapped_before_the_lstat_is_refused(self):
        # #928 F1 residual: the album folder becomes a symlink to an outside
        # folder after the realpath check but before the lstat, so the lstat
        # and the open agree on the outside file; /proc says where it is.
        folder, rid = self._album()
        outside = self.outside / "album"
        outside.mkdir()
        (outside / "01 First.flac").write_bytes(b"OUTSIDE")
        real_lstat = os.lstat
        swapped = []

        def swap_then_lstat(p, *a, **kw):
            # Only the resolver's own final lstat: earlier ones (rglob, islink)
            # come before its realpath check, which would catch the swap.
            caller = sys._getframe(1).f_code.co_name
            if not swapped and caller == "_pending_review_audio_file" and str(p).endswith("01 First.flac"):
                swapped.append(1)
                folder.rename(folder.with_name(folder.name + " aside"))
                folder.symlink_to(outside, target_is_directory=True)
            return real_lstat(p, *a, **kw)
        with mock.patch.object(irs.os, "lstat", side_effect=swap_then_lstat):
            resp = self._get(rid, 0)
        self.assertEqual(swapped, [1])
        self.assertEqual(resp.status_code, 404)
        self.assertNotIn(b"OUTSIDE", resp.get_data())

    def test_file_vanished_after_the_check_is_the_same_404(self):
        _folder, rid = self._album()
        self._after_check(lambda path: path.unlink())
        resp = self._get(rid, 0)
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.get_json()["error"], "This file is no longer in the download folder.")

    def test_requires_auth(self):
        _folder, rid = self._album()
        with mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_DISABLED": "0",
                                          "BEETS_WEB_AUTH_TOKEN": "t" * 40}):
            resp = self._get(rid, 0)
        self.assertIn(resp.status_code, (401, 503))
        self.assertNotIn(b"FIRST", resp.get_data())


class ComparisonSourceIndexTests(unittest.TestCase):
    def test_rows_carry_the_local_candidate_index(self):
        candidates = [{"title": "Alpha", "path": "/d/a/01.flac", "track": 1, "disc": 1},
                      {"title": "Bravo", "path": "/d/a/02.flac", "track": 2, "disc": 1}]
        tracklist = {"tracks": [{"title": "Bravo", "track": 1, "mb_trackid": "x"},
                                {"title": "Zulu", "track": 2, "mb_trackid": "y"}]}
        with mock.patch.object(irs, "_album_track_fingerprint_check", return_value={"status": "unknown"}), \
                mock.patch.object(irs, "_source_stat_identity", return_value=(None, None)):
            rows = irs._candidate_track_build_comparison("rid", tracklist, candidates)["comparison"]
        by_path = {r["source_path"]: r["source_index"] for r in rows if r["source_path"]}
        self.assertEqual(by_path, {"/d/a/02.flac": 1, "/d/a/01.flac": 0})
        self.assertIsNone(next(r for r in rows if r["status"] == "missing")["source_index"])


if __name__ == "__main__":
    unittest.main()
