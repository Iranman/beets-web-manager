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

    def test_single_file_row_has_nothing_to_play(self):
        # #928 B2: a single-file row has no local candidates (Review cannot
        # import a file source), so there is no index to stream.
        single = self.downloads / "Loose Single.flac"
        single.write_bytes(b"SINGLE-bytes")
        rid = self._write_pending(single)
        self.assertEqual(irs._candidate_track_local_candidates(str(single)), [])
        self.assertEqual(self._get(rid, 0).status_code, 404)

    def _after_check(self, act):
        """Run ``act(path)`` between the route's checks and its open (#928 F1)."""
        real = routes_import._pending_review_audio_file

        def checked_then(*args, **kwargs):
            found = real(*args, **kwargs)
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

    def test_file_deleted_and_recreated_after_the_check_is_refused(self):
        # #928 B1: on Linux the new file usually gets the freed inode, so
        # (st_dev, st_ino) alone would pass; size and times must also match.
        _folder, rid = self._album()

        def recreate(path):
            path.unlink()
            path.write_bytes(b"SWAPPED-in")
        self._after_check(recreate)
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
        # A plain replacement, not side_effect: under side_effect the caller
        # frame would be mock's own, and the swap would never fire.
        with mock.patch.object(irs.os, "lstat", swap_then_lstat):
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

    # Seeking: each seek is a new Range request; the queue parse and folder
    # walk must not repeat for each one, but nothing may be served stale.
    def _counted(self):
        reads = mock.patch.object(irs, "_read_pending_snapshot", wraps=irs._read_pending_snapshot)
        walks = mock.patch.object(irs, "_candidate_track_local_candidates",
                                  wraps=irs._candidate_track_local_candidates)
        return reads, walks

    def test_seeks_parse_the_queue_and_walk_the_folder_once(self):
        _folder, rid = self._album()
        reads, walks = self._counted()
        with reads as r, walks as w:
            for start in range(8):
                resp = self._get(rid, 0, {"Range": f"bytes={start}-{start + 1}"})
                self.assertEqual(resp.status_code, 206)
                self.assertEqual(resp.get_data(), b"FIRST-0123456789"[start:start + 2])
        self.assertEqual(r.call_count, 1)
        self.assertEqual(w.call_count, 1)

    def test_row_removed_from_queue_is_refused_at_once(self):
        _folder, rid = self._album()
        self.assertEqual(self._get(rid, 0).status_code, 200)
        self.pending_file.write_text("[]", encoding="utf-8")
        self.assertEqual(self._get(rid, 0).status_code, 404)

    def test_file_removed_or_changed_is_never_served_from_cache(self):
        folder, rid = self._album()
        self.assertEqual(self._get(rid, 1).status_code, 200)
        (folder / "02 Second.flac").write_bytes(b"CHANGED")
        resp = self._get(rid, 1)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_data(), b"CHANGED")
        (folder / "02 Second.flac").unlink()
        self.assertEqual(self._get(rid, 1).status_code, 404)

    def test_folder_change_renumbers_instead_of_serving_the_old_index(self):
        folder, rid = self._album()
        self.assertEqual(self._get(rid, 0).get_data(), b"FIRST-0123456789")
        (folder / "00 Intro.flac").write_bytes(b"INTRO")
        # Some filesystems keep the folder mtime coarse; force a change.
        st = os.stat(folder)
        os.utime(folder, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        self.assertEqual(self._get(rid, 0).get_data(), b"INTRO")

    def test_cache_expires(self):
        _folder, rid = self._album()
        reads, walks = self._counted()
        with reads as r, walks as w:
            self._get(rid, 0)
            with mock.patch.object(irs.time, "monotonic",
                                   return_value=irs.time.monotonic() + irs._PENDING_AUDIO_CACHE_TTL + 1):
                self.assertEqual(self._get(rid, 0).status_code, 200)
        self.assertEqual(w.call_count, 2)


    # ``file=``: the recovery card has only the staged file's basename
    # (identity_equivalence[].file), never a source_index.
    def _get_file(self, review_id, name, headers=None, **extra):
        qs = urllib.parse.urlencode({"id": review_id, "file": name, **extra})
        resp = self.client.get(f"{URL}?{qs}", headers=headers or {})
        resp.get_data()
        resp.close()
        return resp

    def test_file_selector_streams_the_exact_basename(self):
        _folder, rid = self._album()
        resp = self._get_file(rid, "02 Second.flac")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_data(), b"SECOND-abcdefghij")
        self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
        resp = self._get_file(rid, "01 First.flac", {"Range": "bytes=0-4"})
        self.assertEqual(resp.status_code, 206)
        self.assertEqual(resp.get_data(), b"FIRST")
        self.assertEqual(resp.headers.get("Content-Range"), "bytes 0-4/16")

    def test_file_selector_refuses_anything_but_an_exact_basename(self):
        folder, rid = self._album()
        self._write_audio(self.downloads / "x.flac")  # one level up, outside the row
        nul = chr(0)
        for name in ("", "missing.flac", "01 first.flac", " 01 First.flac", "01 First",
                     "../x.flac", "..", ".", "a/b", "a" + chr(92) + "b",
                     "Artist - Album/01 First.flac", "01 First.flac" + nul, nul,
                     str(folder / "01 First.flac"), str(self.downloads / "x.flac")):
            resp = self._get_file(rid, name)
            self.assertEqual(resp.status_code, 404, repr(name))
            self.assertNotIn(b"FIRST", resp.get_data())

    def test_file_selector_needs_exactly_one_selector(self):
        _folder, rid = self._album()
        self.assertEqual(self._get_file(rid, "01 First.flac", track=0).status_code, 404)
        self.assertEqual(self._get_file(rid, "01 First.flac", track="").status_code, 404)
        resp = self.client.get(f"{URL}?{urllib.parse.urlencode({'id': rid})}")
        resp.close()
        self.assertEqual(resp.status_code, 404)

    def test_file_selector_needs_a_pending_row(self):
        folder, _rid = self._album()
        for rid in (str(folder), f"recovery:{folder}", f"pending:{self.downloads / 'Not Queued'}"):
            self.assertEqual(self._get_file(rid, "01 First.flac").status_code, 404, rid)

    def test_same_name_on_two_discs_is_ambiguous(self):
        folder = self.downloads / "Two Discs"
        (folder / "CD 01").mkdir(parents=True)
        (folder / "CD 02").mkdir()
        (folder / "CD 01" / "01 Intro.flac").write_bytes(b"DISC-ONE")
        (folder / "CD 02" / "01 Intro.flac").write_bytes(b"DISC-TWO")
        (folder / "CD 02" / "02 Only.flac").write_bytes(b"ONLY-HERE")
        rid = self._write_pending(folder)
        self.assertEqual(self._get_file(rid, "01 Intro.flac").status_code, 404)
        self.assertEqual(self._get_file(rid, "02 Only.flac").get_data(), b"ONLY-HERE")
        self.assertEqual(self._get(rid, 1).get_data(), b"DISC-TWO")  # track= unchanged

    def test_file_and_track_lookups_are_cached_apart(self):
        _folder, rid = self._album()
        self.assertEqual(self._get(rid, 0).get_data(), b"FIRST-0123456789")
        self.assertEqual(self._get_file(rid, "02 Second.flac").get_data(), b"SECOND-abcdefghij")
        self.assertEqual(self._get_file(rid, "nope.flac").status_code, 404)
        self.assertEqual(self._get(rid, 0).get_data(), b"FIRST-0123456789")

    def test_recovery_row_for_a_slot_deferred_folder_streams_its_file(self):
        # A recovery download's unverified file sits in the ARCH-030 B2
        # sibling (<staged>__slot_deferred) under _beets_missing_import. The
        # Review hand-off must queue the row on that folder (the one holding
        # the file), so the card's basename resolves there.
        import backend.pending_review_store as prs
        from backend.slskd import SLOT_DEFERRED_SUFFIX
        stage = self.downloads / "_beets_missing_import"
        staged = stage / "rec-0123456789abcdef-Artist - Album"
        slot = stage / f"{staged.name}{SLOT_DEFERRED_SUFFIX}"
        staged.mkdir(parents=True)
        (staged / "01 Kept.flac").write_bytes(b"VERIFIED")
        slot.mkdir()
        (slot / "03 Song.flac").write_bytes(b"DEFERRED-SONG")
        carrier = {"carrier_id": "c1", "existing_album_id": 7, "state": "review_required",
                   "mb_releasegroupid": "11111111-1111-1111-1111-111111111111"}
        with mock.patch.object(prs, "_library_album_ids_for_folder", return_value=[]):
            self.assertTrue(prs._queue_folder_for_manual_review(
                str(slot), {"album": "Album", "albumartist": "Artist"}, "confirm", [],
                allow_existing=True, carrier=carrier))
        rows = [r for r in prs._load_pending_reviews(prune_resolved=False) if isinstance(r, dict)]
        self.assertEqual([r.get("path") for r in rows], [str(slot)])
        self.assertTrue(rows[0]["suggestion"].get("recovery"))
        rid = "pending:" + rows[0]["path"]
        resp = self._get_file(rid, "03 Song.flac")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_data(), b"DEFERRED-SONG")
        # The verified sibling's file is not part of this row.
        self.assertEqual(self._get_file(rid, "01 Kept.flac").status_code, 404)


class RecoveryRowAudioTests(unittest.TestCase):
    """``recovery:<carrier id>``: the carrier-only Review row (a carrier the
    advancer keeps in review_required) plays its staged file by name."""

    setUp_fixture = _fixture.ImportReviewCleanupPathBoundaryTests.setUp
    tearDown = _fixture.ImportReviewCleanupPathBoundaryTests.tearDown
    RG = "11111111-1111-1111-1111-111111111111"

    def setUp(self):
        self.setUp_fixture()
        import shutil
        import tempfile
        import backend.recovery_carrier as rc
        # Its own folder: Windows keeps the SQLite file open past the test.
        carriers = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, carriers, True)
        self.addCleanup(rc._store_registry.clear)
        p = mock.patch.dict(os.environ, {"RECOVERY_CARRIER_STATE_DIR": carriers})
        p.start()
        self.addCleanup(p.stop)
        irs._pending_audio_cache.clear()
        stage = self.downloads / "_beets_missing_import"
        self.staged = stage / "rec-0123456789abcdef-Artist - Album"
        self.slot = stage / f"{self.staged.name}__slot_deferred"
        self.staged.mkdir(parents=True)
        (self.staged / "01 Kept.flac").write_bytes(b"KEPT-FILE")
        self.slot.mkdir()
        (self.slot / "03 Song.flac").write_bytes(b"DEFERRED-SONG")

    def _carrier(self, state="review_required", folders=None):
        import backend.recovery_carrier as rc
        c = rc.create_carrier(existing_album_id=7, mb_releasegroupid=self.RG, state=state)
        for folder in folders if folders is not None else (self.staged, self.slot):
            rc.bind_staged_folder(c["carrier_id"], str(folder))
        return "recovery:" + c["carrier_id"]

    def _get(self, review_id, name=None, headers=None, **extra):
        args = {"id": review_id, **({"file": name} if name is not None else {}), **extra}
        resp = self.client.get(f"{URL}?{urllib.parse.urlencode(args)}", headers=headers or {})
        resp.get_data()
        resp.close()
        return resp

    def test_streams_by_name_from_the_slot_or_the_staged_folder(self):
        rid = self._carrier()
        resp = self._get(rid, "03 Song.flac")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_data(), b"DEFERRED-SONG")
        self.assertEqual(self._get(rid, "01 Kept.flac").get_data(), b"KEPT-FILE")
        resp = self._get(rid, "03 Song.flac", {"Range": "bytes=0-7"})
        self.assertEqual(resp.status_code, 206)
        self.assertEqual(resp.get_data(), b"DEFERRED")

    def test_unknown_carrier_is_refused(self):
        self._carrier()
        for rid in ("recovery:nope", "recovery:", "recovery:../x"):
            self.assertEqual(self._get(rid, "03 Song.flac").status_code, 404, rid)

    def test_carrier_not_in_review_required_is_refused(self):
        for state in ("created", "downloaded", "imported", "failed"):
            rid = self._carrier(state=state)
            self.assertEqual(self._get(rid, "03 Song.flac").status_code, 404, state)

    def test_folder_outside_the_download_roots_is_refused(self):
        away = self.outside / "album"
        away.mkdir()
        (away / "03 Song.flac").write_bytes(b"OUTSIDE")
        lib = self.music / "Artist" / "Album"
        lib.mkdir(parents=True)
        (lib / "03 Song.flac").write_bytes(b"LIBRARY")
        for folder in (away, lib):
            resp = self._get(self._carrier(folders=[folder]), "03 Song.flac")
            self.assertEqual(resp.status_code, 404, folder)
            self.assertNotIn(b"OUTSIDE", resp.get_data())
            self.assertNotIn(b"LIBRARY", resp.get_data())

    def test_name_gone_after_a_restage_is_refused(self):
        rid = self._carrier()
        # A restage copies and renames to "{track:02d} {title}": the name the
        # evidence recorded is then in no bound folder.
        (self.slot / "03 Song.flac").rename(self.slot / "03 Song (Album Version).flac")
        self.assertEqual(self._get(rid, "03 Song.flac").status_code, 404)

    def test_index_and_path_values_are_refused(self):
        rid = self._carrier()
        self.assertEqual(self._get(rid, track=0).status_code, 404)
        self.assertEqual(self._get(rid, "03 Song.flac", track=0).status_code, 404)
        for name in ("", "../01 Kept.flac", str(self.slot / "03 Song.flac"),
                     f"{self.slot.name}/03 Song.flac"):
            self.assertEqual(self._get(rid, name).status_code, 404, name)


class SingleFileRevalidationTests(unittest.TestCase):
    """#928 B2: start_folder_import_with_id refuses a file source, so a
    single-file row's revalidation must never advertise an import."""

    setUp = _fixture.ImportReviewCleanupPathBoundaryTests.setUp
    tearDown = _fixture.ImportReviewCleanupPathBoundaryTests.tearDown

    def test_single_file_row_is_never_importable(self):
        import backend.import_service as isvc
        rg, rel = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
        single = self.downloads / "Artist - First Song.flac"
        single.write_bytes(b"x" * 64)
        item = {"path": str(single), "folder_name": single.name,
                "suggestion": {"mb_releasegroupid": rg, "mb_albumid": rel, "identity_validated": True, "confidence": 0.95},
                "evidence": {"folder": {"guessed_artist": "Artist"}}}
        tracks = {"ok": True, "release_group": rg, "release_title": "Album", "release_artist": "Artist", "date": "2020",
                  "tracks": [{"title": "First Song", "track": 1, "mb_trackid": "33333333-3333-3333-3333-333333333333"}]}
        allows = {"ok": True, "matching_decision": {"action_allowed": True, "manual_import_allowed": True}}

        def preview(payload):
            return {"safe": True, "tracks_to_import_count": len(payload.get("selected_source_files") or []),
                    "destination_source": "beets", "real_conflict_count": 0}
        with mock.patch.object(irs, "_load_pending_reviews", return_value=[item]), \
                mock.patch.object(irs, "_fetch_mb_release_tracklist", return_value=tracks), \
                mock.patch.object(irs, "_mb_release_group_candidates", return_value=[{"mb_albumid": rel}]), \
                mock.patch.object(irs, "_album_track_fingerprint_check", return_value={"status": "no_result"}), \
                mock.patch.object(irs, "_run_ai_release_preflight", return_value=allows), \
                mock.patch.object(irs, "_update_pending_review_revalidation", return_value=True), \
                mock.patch.object(isvc, "_cached_import_target_preview", side_effect=preview), \
                mock.patch.object(isvc, "_pending_review_matches", return_value=True), \
                mock.patch.object(isvc, "_pending_review_is_quality_upgrade", return_value=False), \
                mock.patch.object(irs, "_import_review_start_auto_import",
                                  return_value={"queued": True, "job_id": "J"}) as start:
            out = irs._run_import_review_revalidation({f"pending:{single}"}, auto_enqueue=True)
        row = out["items"][0]
        match = row.get("selected_match") or {}
        self.assertFalse(match.get("is_importable"))
        self.assertFalse(match.get("manual_import_allowed"))
        self.assertNotEqual(match.get("preflight_status"), "passed")
        self.assertFalse((row.get("eligibility") or {}).get("eligible"))
        self.assertFalse(start.called)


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
