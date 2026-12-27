"""Approving a missing-track Review row adds the track to the album the user
already owns (PR #961 follow-up).

The row (pending_review_store, ``missing_track_review``) names the existing
album but stores no track list, mb_valid False, and its file was kept because
AcoustID returned REVIEW (a different MusicBrainz recording of the same song).
Both Review buttons -- Repair with ID (``/api/albums/reimport-disk``) and
Confirm match & import (import-with-id) -- must:
  * merge the track onto the existing album in its MusicBrainz slot;
  * never leave a second, one-track album;
  * consume the Review row's file and resolve the row, never strand it.
A REJECT verdict (a different song) still refuses, and an unattended caller
gets no relaxation from the stored row.
"""
import contextlib
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import backend.import_service as isvc
import backend.pending_review_store as store

REL = "11111111-1111-1111-1111-111111111111"
RG = "22222222-2222-2222-2222-222222222222"
EXISTING, IMPORTED = 1810, 1811
TRACK1 = {"disc": 1, "track": 1, "title": "In Your Eyes", "mb_trackid": "rec-1"}
TRACK2 = {"disc": 1, "track": 2, "title": "The Big Blue", "mb_trackid": "rec-2"}


class _Harness(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.src = str(Path(tmp.name) / "downloads" / "Brookes Brothers" / "In Your Eyes")
        Path(self.src).mkdir(parents=True)
        self.file = str(Path(self.src) / "02 - The Big Blue.flac")
        Path(self.file).write_bytes(b"x")
        self.staged = str(Path(tmp.name) / "downloads" / "_beets_missing_import" / "staged")
        self.items = {EXISTING: [{"id": 51, **TRACK1}]}
        self.planned, self.reviews, self.removed, self.deleted = {}, [], [], []
        self.jobs = {}
        self.verdict = {"decision": "review", "reason": "a different recording of the same song"}
        self.rows = [{"path": self.src, "suggestion": {
            "albumartist": "Brookes Brothers", "album": "In Your Eyes / The Big Blue",
            "mb_valid": False, "mb_albumid": "", "rejected_mb_albumid": REL,
            "hint_mb_releasegroupid": RG, "missing_track_review": True,
            "allow_existing_review": True, "existing_album_ids": [EXISTING]}}]

        def run_now(fn, label="", metadata=None):
            job_id = f"job-{len(self.jobs) + 1}"
            log = []
            self.jobs[job_id] = {"status": "running", "log": log}
            try:
                self.jobs[job_id].update(status="completed", result=fn(log))
            except Exception as ex:
                self.jobs[job_id].update(status="failed", error=str(ex))
            return types.SimpleNamespace(job_id=job_id)

        def wait_child(job_id, log, cancel_event=None, **kw):
            job = self.jobs[job_id]
            log.extend(job["log"])
            if job["status"] != "completed":
                raise RuntimeError(job.get("error"))

        def plan(payload, *a, **k):
            self.planned = dict(payload)
            return {"ok": True, "operation_id": "op-1"}

        def apply(*a, **k):
            # Beets keeps the one new file as its own album (duplicate_action keep).
            self.items[IMPORTED] = [{"id": 92, "path": "/music/x/02.flac", "length": 300.0, **TRACK2}]
            return {"ok": True, "album_id": IMPORTED, "mb_releasegroupid": RG}

        def merge(aid, existing, *a, **k):
            self.items[existing] += self.items.pop(aid)
            return existing

        def scan(folder, album_id, mbid, log):
            if not self.scan_ok:
                return {"ok": False}
            return {"ok": True, "useful_files": [self.file], "wanted_tracks": [TRACK2],
                    "missing_count": 1, "artist": "Brookes Brothers", "album": "In Your Eyes"}

        def queue(folder, suggestion, reason, log, **kw):
            self.reviews.append(reason)
            return True

        self.scan_ok = True
        self.repair_in_place = mock.MagicMock()
        cw = isvc.composite_workflows
        album = {"id": EXISTING, "albumartist": "Brookes Brothers", "mb_albumid": REL, "mb_releasegroupid": RG}
        for target, name, kw in (
            (isvc.jobs, "start_python", {"side_effect": run_now}),
            (isvc.job_contract, "held", {"side_effect": lambda *a, **k: contextlib.nullcontext()}),
            (isvc, "_wait_for_child_job", {"side_effect": wait_child}),
            (cw, "inspect_import_source", {"side_effect": lambda path, *_a, **_k: {
                "ok": True, "path": path, "audio_file_count": 1}}),
            (cw, "get_album", {"side_effect": lambda aid: dict(album, id=aid)}),
            (cw, "find_all_items_by_album_id", {"side_effect": lambda aid: list(self.items.get(int(aid), []))}),
            (cw, "plan_confirmed_import", {"side_effect": plan}),
            (cw, "apply_confirmed_import", {"side_effect": apply}),
            (cw, "fetch_and_embed_album_art", {"return_value": {"ok": True}}),
            (store, "_load_pending_reviews", {"side_effect": lambda **_k: list(self.rows)}),
            (isvc, "_pending_review_is_quality_upgrade", {"return_value": False}),
            (isvc, "_review_row_is_torrent_source", {"return_value": False}),
            (isvc, "_has_hardlinked_file", {"return_value": False}),
            (isvc, "_library_album_ids_for_folder", {"return_value": []}),
            (isvc, "_resolve_album_release_for_import", {"return_value": REL}),
            # Risk 1: a one-file folder never passes the whole-release preflight.
            (isvc, "_folder_release_preflight", {"return_value": {"ok": False, "matches": 1, "expected": 2}}),
            (isvc, "_album_mb_completeness", {"return_value": {
                "missing": [TRACK2], "missing_count": 1, "in_library": 1, "expected_count": 2}}),
            (isvc, "_source_audio_missing_track_scan", {"side_effect": scan}),
            (isvc, "_stage_selected_audio_files", {"side_effect": self._stage}),
            (isvc, "_recovery_rebind_restaged", {}),
            (isvc, "_reimport_repair_in_place", {"new": self.repair_in_place}),
            (isvc, "_prune_stale_wanted_rows_before_import", {}),
            (isvc, "_validate_import_source_audio", {}),
            (isvc, "_preserve_torrent_source_path", {"return_value": False}),
            (isvc, "_fetch_mb_release_tracklist", {"return_value": {
                "ok": True, "release_group": RG, "artist": "Brookes Brothers", "title": "In Your Eyes",
                "tracks": [TRACK1, TRACK2]}}),
            # The real AcoustID merge gate, fed the file's REVIEW verdict.
            (isvc, "_album_item_abs_path", {"side_effect": lambda p: p}),
            (isvc, "_acoustid_lookup_cached_outcome", {"return_value": types.SimpleNamespace(
                data=[{"mb_trackid": "rec-single"}])}),
            (isvc, "acoustid_failure_status", {"return_value": ""}),
            (isvc, "verify_audio_against_request", {"side_effect": lambda *a, **k: dict(self.verdict)}),
            (isvc, "_merge_imported_album_into_existing", {"side_effect": merge}),
            (isvc, "_queue_folder_for_manual_review", {"side_effect": queue}),
            (isvc, "_ai_match_evidence_packet", {"return_value": {}}),
            (isvc, "_build_folder_evidence", {"return_value": {}}),
            (isvc, "_record_recent_import_for_album", {}),
            (isvc, "_remove_pending_review_for_path", {"side_effect": lambda p, _log: self.removed.append(p)}),
            (isvc, "_delete_source_if_proven_in_library", {
                "side_effect": lambda p, *a: self.deleted.append(p) or {"deleted": True}}),
            (isvc, "_invalidate_lib_cache", {}),
            (isvc, "_trigger_plex_refresh", {}),
            (isvc.recovery_carrier, "load_for_folder", {"return_value": None}),
        ):
            patcher = mock.patch.object(target, name, **kw)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _stage(self, aldir, files, *a, **k):
        Path(self.staged).mkdir(parents=True, exist_ok=True)
        for f in files:
            (Path(self.staged) / Path(f).name).write_bytes(b"x")
        return self.staged

    def _reimport(self, **payload):
        """Repair with ID: the body ImportReviewPage sends, through the route's call."""
        body = {"aldir": self.src, "mb_albumid": REL, "existing_album_id": EXISTING,
                "albumartist": "Brookes Brothers", "skip_import_lock": True, **payload}
        resp, code = isvc.start_reimport_disk(body, human_review=True)
        self.assertEqual(code, 200, resp)
        return self.jobs[resp["job_id"]]

    def _assert_filled(self, job):
        self.assertEqual(job["status"], "completed", job)
        self.assertEqual(job["result"]["album_ids"], [EXISTING])
        self.assertEqual(self.planned["existing_album_id"], EXISTING)
        self.assertTrue(self.planned["allow_missing_tracks"])
        # The track is on the existing album, in its MusicBrainz slot ...
        on_album = {(r["disc"], r["track"], r["mb_trackid"]) for r in self.items[EXISTING]}
        self.assertEqual(on_album, {(1, 1, "rec-1"), (1, 2, "rec-2")})
        # ... and no second album is left behind.
        self.assertNotIn(IMPORTED, self.items)
        self.repair_in_place.assert_not_called()
        self.assertEqual(self.reviews, [])
        self.assertIn(self.src, self.removed)


class RepairWithIdTests(_Harness):
    def test_approved_row_fills_the_existing_album_and_consumes_the_file(self):
        job = self._reimport()
        self._assert_filled(job)
        self.assertEqual(self.planned["source_folder"], self.staged)
        # The Review row's own folder: deleted on proof, its row removed.
        self.assertEqual(self.deleted, [self.src])
        self.assertTrue(any("merged on the person's approval in Review" in line for line in job["log"]),
                        job["log"])

    def test_the_album_id_comes_from_the_stored_row_when_the_body_has_none(self):
        self._assert_filled(self._reimport(existing_album_id=None))

    def test_manual_override_imports_the_file_instead_of_repairing_in_place(self):
        # Risk 2: the scan maps no file, preflight fails, the override is used.
        self.scan_ok = False
        job = self._reimport(manual_mbid_override=True)
        self._assert_filled(job)
        self.assertEqual(self.planned["source_folder"], self.src)
        self.assertTrue(self.planned["use_move"])  # the download itself is consumed

    def test_a_different_song_is_still_refused(self):
        self.verdict = {"decision": "reject", "recording_id": "rec-single"}
        job = self._reimport()
        self.assertEqual(job["status"], "failed", job)
        # Refused before any import: no second album, the row is left as it was.
        self.assertNotIn(IMPORTED, self.items)
        self.assertEqual(self.reviews, [])
        self.assertNotIn(self.src, self.removed)
        self.assertEqual(self.deleted, [])

    def test_an_unattended_caller_gets_no_relaxation(self):
        # Acquisition's internal fill (no human_review) for the same folder:
        # the REVIEW verdict still blocks the merge.
        resp, code = isvc.start_reimport_disk(
            {"aldir": self.src, "mb_albumid": REL, "existing_album_id": EXISTING,
             "wanted_tracks": [TRACK2], "skip_import_lock": True})
        self.assertEqual(code, 200, resp)
        job = self.jobs[resp["job_id"]]
        self.assertEqual(job["status"], "failed", job)
        self.assertEqual(len(self.reviews), 1)
        self.assertEqual(self.deleted, [])

    def test_a_row_without_the_missing_track_flag_is_not_a_fill(self):
        del self.rows[0]["suggestion"]["missing_track_review"]
        job = self._reimport()
        self.assertEqual(job["status"], "failed", job)  # preflight -> Review, as before
        self.assertNotIn(IMPORTED, self.items)
        self.assertEqual(self.planned, {})


    def test_a_closed_row_grants_nothing(self):
        for status in ("imported", "import_queued", "import_enqueueing"):
            with self.subTest(status=status):
                self.rows[0]["status"] = status
                job = self._reimport()
                self.assertEqual(job["status"], "failed", job)
                self.assertEqual(self.planned, {})

    def test_nothing_missing_refuses_instead_of_merging_unchecked(self):
        # N2: a manual override with no missing track (complete album, or the
        # MusicBrainz lookup failed) has no AcoustID target, so it must refuse.
        self.scan_ok = False
        for comp in ({"return_value": {"missing": [], "missing_count": 0, "in_library": 2,
                                       "expected_count": 2}},
                     {"side_effect": RuntimeError("musicbrainz down")}):
            with self.subTest(comp=list(comp)[0]), mock.patch.object(isvc, "_album_mb_completeness", **comp):
                job = self._reimport(manual_mbid_override=True)
                self.assertEqual(job["status"], "failed", job)
                self.assertIn("nothing was imported", job["error"])
                self.assertEqual(self.planned, {})
                self.assertNotIn(IMPORTED, self.items)
                self.assertEqual({r["mb_trackid"] for r in self.items[EXISTING]}, {"rec-1"})
                self.assertEqual(self.reviews, [])
                self.assertNotIn(self.src, self.removed)
                self.repair_in_place.assert_not_called()

    def test_a_failed_auto_enqueue_still_grants(self):
        self.rows[0]["status"] = "auto_enqueue_failed"
        self._assert_filled(self._reimport())

    def test_a_swapped_album_drops_the_approval(self):
        # Album 1810 is gone and the lookup finds another album: the approval
        # was for 1810 only.
        cw = isvc.composite_workflows
        with mock.patch.object(cw, "get_album", side_effect=lambda aid: None if aid == EXISTING else {
                "id": aid, "mb_albumid": REL, "mb_releasegroupid": RG}), \
                mock.patch.object(cw, "find_all_albums_by_mb_albumid", return_value=[{"id": 1900}], create=True):
            job = self._reimport()
        self.assertNotEqual(job["status"], "completed", job)
        self.assertTrue(any("does not carry over" in line for line in job["log"]), job["log"])
        self.assertNotIn(IMPORTED, self.items)

    def test_unproven_source_after_a_fill_closes_the_row(self):
        with mock.patch.object(isvc, "_delete_source_if_proven_in_library", return_value={"deleted": False}), \
                mock.patch.object(isvc, "_mark_pending_review_status") as mark:
            job = self._reimport()
        self.assertEqual(job["status"], "completed", job)
        self.assertNotIn(self.src, self.removed)
        mark.assert_called_once()
        self.assertEqual(mark.call_args.args[:2], (self.src, "imported"))


class _ConfirmHarness(_Harness):
    def setUp(self):
        super().setUp()
        for name, kw in (
            ("_resolve_import_review_source_path", {"side_effect": lambda raw, **_k: (Path(raw), None)}),
            ("_contained_real_dir", {"side_effect": Path}),
            ("_import_review_selected_source_files", {"side_effect": lambda folder, files, mapping:
                                                      [Path(f) for f in files]}),
            ("_selected_sources_need_copy", {"return_value": False}),
        ):
            patcher = mock.patch.object(isvc, name, **kw)
            patcher.start()
            self.addCleanup(patcher.stop)


class ConfirmImportTests(_ConfirmHarness):
    def test_confirm_match_and_import_fills_the_existing_album(self):
        # confirmImportSubmission sends no existing_album_id.
        resp, code = isvc.start_folder_import_with_id({
            "path": self.src, "mb_albumid": REL, "mb_releasegroupid": RG,
            "selected_source_files": [self.file], "queue_review": True}, human_review=True)
        self.assertEqual(code, 200, resp)
        parent = self.jobs[resp["job_id"]]
        self.assertEqual(parent["status"], "completed", parent)
        child = next(j for jid, j in self.jobs.items() if jid != resp["job_id"])
        self._assert_filled(child)

    def test_an_in_process_caller_gets_no_grant(self):
        with mock.patch.object(isvc, "_start_reimport_disk_job_internal") as child:
            isvc.start_folder_import_with_id({
                "path": self.src, "mb_albumid": REL, "mb_releasegroupid": RG,
                "selected_source_files": [self.file], "queue_review": True})
        for call in child.call_args_list:
            self.assertFalse(call.kwargs.get("review_confirmed_fill"))


class SingletonAttachTests(_ConfirmHarness):
    """#983 F1-b: "Add to existing album" on a singleton Review row. The row is
    stored under the FILE (singleton_import_service); the body names its folder
    and the one selected file (``suggestion.singleton.attach``)."""

    def setUp(self):
        super().setUp()
        self.other = str(Path(self.src) / "05 - Unrelated Loose Track.flac")
        Path(self.other).write_bytes(b"y")
        self.rows = [{"path": self.file, "suggestion": {
            "artist": "Brookes Brothers", "title": "The Big Blue", "singleton_review": True,
            "missing_track_review": True, "allow_existing_review": True, "existing_album_ids": [EXISTING],
            "mb_albumid": REL, "hint_mb_releasegroupid": RG}}]

        # Worst case for the folder: the source scan maps every audio file it
        # is shown, so only the staging decides which files reach Beets.
        def scan(folder, album_id, mbid, log):
            files = sorted(str(p) for p in Path(folder).iterdir() if p.suffix == ".flac")
            return {"ok": True, "useful_files": files, "wanted_tracks": [TRACK2], "missing_count": 1,
                    "artist": "Brookes Brothers", "album": "In Your Eyes"}
        patcher = mock.patch.object(isvc, "_source_audio_missing_track_scan", side_effect=scan)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_attach_imports_only_the_selected_file_into_the_existing_album(self):
        resp, code = isvc.start_folder_import_with_id({
            "path": self.src, "selected_source_files": [self.file], "mb_albumid": REL,
            "mb_releasegroupid": RG, "existing_album_id": EXISTING}, human_review=True)
        self.assertEqual(code, 200, resp)
        parent = self.jobs[resp["job_id"]]
        self.assertEqual(parent["status"], "completed", parent)
        children = [j for jid, j in self.jobs.items() if jid != resp["job_id"]]
        self.assertEqual(len(children), 1, self.jobs)
        child = children[0]
        self.assertEqual(child["status"], "completed", child)
        # The existing album gains exactly the selected track; no second album.
        self.assertEqual(child["result"]["album_ids"], [EXISTING])
        self.assertEqual({(r["disc"], r["track"], r["mb_trackid"]) for r in self.items[EXISTING]},
                         {(1, 1, "rec-1"), (1, 2, "rec-2")})
        self.assertNotIn(IMPORTED, self.items)
        self.repair_in_place.assert_not_called()
        # Only the selected file reached Beets; the folder's other file did not.
        self.assertEqual(self.planned["source_folder"], self.staged)
        self.assertEqual(sorted(p.name for p in Path(self.staged).iterdir()), [Path(self.file).name])
        self.assertTrue(Path(self.other).exists())
        self.assertEqual(self.deleted, [])
        # The file-keyed singleton Review row is removed.
        self.assertIn(self.file, self.removed)
        self.assertNotIn(self.src, self.removed)


    def _attach(self, files, **extra):
        return isvc.start_folder_import_with_id({
            "path": self.src, "selected_source_files": files, "mb_albumid": REL,
            "mb_releasegroupid": RG, "existing_album_id": EXISTING, **extra}, human_review=True)

    def test_a_different_song_is_refused_and_the_row_stays(self):
        self.verdict = {"decision": "reject", "recording_id": "rec-single"}
        resp, code = self._attach([self.file])
        self.assertEqual(code, 200, resp)
        self.assertEqual(self.jobs[resp["job_id"]]["status"], "failed", self.jobs)
        self.assertNotIn(IMPORTED, self.items)
        self.assertEqual({r["mb_trackid"] for r in self.items[EXISTING]}, {"rec-1"})
        self.assertNotIn(self.file, self.removed)
        self.assertTrue(Path(self.file).exists() and Path(self.other).exists())
        self.assertEqual(self.deleted, [])

    def test_only_a_one_file_selection_finds_the_file_row(self):
        # Two files, or none (the whole folder), never read a file-keyed row.
        for files in ([self.file, self.other], []):
            with self.subTest(n=len(files)), \
                    mock.patch.object(isvc, "_start_reimport_disk_job_internal") as child:
                self._attach(files)
            for call in child.call_args_list:
                self.assertFalse(call.kwargs.get("review_confirmed_fill"))
            self.assertNotIn(self.file, self.removed)

    def test_an_in_process_caller_gets_no_grant_from_the_file_row(self):
        with mock.patch.object(isvc, "_start_reimport_disk_job_internal") as child:
            isvc.start_folder_import_with_id({
                "path": self.src, "selected_source_files": [self.file], "mb_albumid": REL,
                "mb_releasegroupid": RG, "existing_album_id": EXISTING})
        for call in child.call_args_list:
            self.assertFalse(call.kwargs.get("review_confirmed_fill"))
        self.assertNotIn(self.file, self.removed)

    def test_a_closed_file_row_grants_nothing(self):
        self.rows[0]["status"] = "imported"
        with mock.patch.object(isvc, "_start_reimport_disk_job_internal") as child:
            self._attach([self.file])
        for call in child.call_args_list:
            self.assertFalse(call.kwargs.get("review_confirmed_fill"))
        self.assertNotIn(self.file, self.removed)

if __name__ == "__main__":
    unittest.main()
