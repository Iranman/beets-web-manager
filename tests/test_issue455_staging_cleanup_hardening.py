"""#455: staging cleanup hardening (follow-ups from the #453 QA/security review).

Deletion-safety regressions. Every test fails on the pre-#455 code and passes
after it. These avoid the fd-relative staging path (`_stage_selected_audio_files_impl`,
which refuses on hosts without O_NOFOLLOW/os.supports_dir_fd, e.g. Windows dev)
by building staged folders and Review rows directly.

Items:
1. An errored/ambiguous audio scan must never resolve/prune a Review row or
   delete a staged folder (fail closed). `_remaining_audio_files` propagates the
   error; the deletion check reads the queue RAW (no pruning loader).
2. A symlinked ``_beets_missing_import`` stage root is refused for deletion.
4. A move-mode import whose verification fails keeps a TERMINAL Review row, so
   the row is not auto-pruned once the move has emptied the source folder.
"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import backend.import_reconciliation_service as irs
import backend.import_service as imp
import backend.library_service as ls
import backend.pending_review_store as prs


def _link_dir(target: Path, link: Path) -> str:
    """Symlink, else (Windows without the privilege) a junction; '' if neither."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return "symlink"
    except (OSError, NotImplementedError):
        pass
    try:
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
        return "junction"
    except (ImportError, AttributeError, OSError):
        return ""


class ErroredScanNeverPrunesOrDeletesTests(unittest.TestCase):
    """#455 item 1: fail closed on an unreadable audio scan."""

    @unittest.skipUnless(os.name == "posix", "needs POSIX chmod to make a directory unreadable")
    def test_remaining_audio_files_propagates_a_scan_error(self):
        # A genuine directory-read error (EACCES/EIO/ESTALE) must RAISE, never
        # return [] (a caller reads [] as "no audio" == resolved/safe-to-delete).
        # Regression: pathlib.rglob SWALLOWS per-directory OSError and returns a
        # PARTIAL list, so the fix walks with os.walk(onerror=reraise). A mocked
        # rglob.side_effect hid that gap -- this uses a REAL unreadable subtree
        # holding the only audio file, which rglob would silently drop.
        geteuid = getattr(os, "geteuid", None)
        if geteuid is not None and geteuid() == 0:
            self.skipTest("root bypasses chmod 000 directory permissions")
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp, "src")
            locked = source / "locked"
            locked.mkdir(parents=True)
            (locked / "only.flac").write_bytes(b"x")  # the ONLY audio, under the locked dir
            os.chmod(locked, 0o000)
            try:
                with mock.patch.object(irs, "_resolve_import_review_source_path",
                                       return_value=(source, None)):
                    with self.assertRaises(OSError):
                        irs._remaining_audio_files(str(source))
            finally:
                os.chmod(locked, 0o755)  # so TemporaryDirectory can clean up

    def test_reconcile_keeps_the_row_when_the_scan_errors(self):
        # A completed import job whose source scan errors must NOT prune the row
        # (pre-#455: empty list -> return None -> row pruned -> folder deletable).
        job = mock.Mock()
        job.status = "success"
        job.job_id = "j1"
        job.log = []
        item = {"status": "import_queued", "auto_import_job_id": "j1",
                "path": "/dl/_beets_missing_import/x", "suggestion": {}}
        with mock.patch.object(irs.jobs, "get", return_value=job), \
                mock.patch.object(irs, "_import_job_resolved_as_already_in_library",
                                  return_value=False), \
                mock.patch.object(irs, "_remaining_audio_files",
                                  side_effect=OSError("unreadable")):
            reconciled, changed = irs._reconcile_pending_review_enqueue_item(item)
        self.assertIsNotNone(reconciled)  # row kept, never pruned
        self.assertEqual(reconciled["status"], "remaining_files_review")
        self.assertTrue(changed)

    def test_deletion_check_reads_raw_queue_not_the_pruning_loader(self):
        # The deletion check must protect a folder whose Review row is present in
        # the queue FILE even if the pruning loader would have dropped it.
        with tempfile.TemporaryDirectory() as tmp:
            folder = os.path.join(tmp, "album")
            store = Path(tmp, "pending.json")
            store.write_text(json.dumps([{"path": folder}]))
            with mock.patch.object(prs, "_AI_PENDING_FILE", store), \
                    mock.patch.object(prs, "_load_pending_reviews", return_value=[]):
                self.assertTrue(
                    prs._pending_review_has_path_or_overlap(folder, unknown=True))

    def test_malformed_queue_list_of_scalars_fails_closed(self):
        # #455 F1: a VALID-JSON queue that is a list of non-dict scalars must
        # fail closed to the caller's `unknown` value (keep the folder), never
        # raise out of the deletion guard.
        with tempfile.TemporaryDirectory() as tmp:
            folder = os.path.join(tmp, "album")
            store = Path(tmp, "pending.json")
            store.write_text(json.dumps(["oops", 123]))
            with mock.patch.object(prs, "_AI_PENDING_FILE", store):
                self.assertTrue(   # unknown=True -> keep the folder
                    prs._pending_review_has_path_or_overlap(folder, unknown=True))
                self.assertFalse(  # unknown=False -> returns that value, no raise
                    prs._pending_review_has_path_or_overlap(folder, unknown=False))


class SymlinkedStageRootRefusedTests(unittest.TestCase):
    """#455 item 2: a symlinked ``_beets_missing_import`` is refused."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.dl = root / "downloads"
        self.dl.mkdir()
        (root / "music").mkdir()
        patches = [
            mock.patch.object(imp, "MUSIC_ROOT", root / "music"),
            mock.patch.object(imp, "DOWNLOADS_ROOT", self.dl),
            mock.patch.object(ls, "DOWNLOADS_ALLOWED_ROOTS", [self.dl]),
            mock.patch.object(ls, "TORRENT_SOURCE_ROOTS", []),
            mock.patch.object(ls, "PLAYLIST_DOWNLOAD_ALLOWED_ROOTS", []),
            # A valid ownership marker everywhere, keyed outside the guard roots,
            # so the ONLY thing that can refuse the path is the symlinked root.
            mock.patch.object(ls, "app_download_marker_valid", lambda folder: True),
            mock.patch.object(ls, "app_download_key_path", lambda: root / "data" / "key"),
            mock.patch.object(imp, "_pending_review_has_path_or_overlap",
                              lambda *a, **k: False),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_real_stage_root_folder_is_app_managed_and_deletable(self):
        # Control: a real (non-symlinked) staged folder is app-managed and removed.
        stage = self.dl / "_beets_missing_import" / "slskd-x"
        stage.mkdir(parents=True)
        self.assertTrue(ls._app_managed_download_path(stage))
        deleted = []
        with mock.patch.object(imp.composite_workflows, "delete_file",
                               side_effect=lambda p: deleted.append(p)):
            self.assertTrue(imp._delete_staged_import_folder(str(stage), []))
        self.assertEqual(deleted, [str(stage.resolve())])

    def test_symlinked_stage_root_is_refused(self):
        # _beets_missing_import is a symlink to a sibling dir still UNDER downloads,
        # so refusal is caused by the symlink itself, not by containment.
        real_target = self.dl / "real_target"
        stage = real_target / "slskd-x"
        stage.mkdir(parents=True)
        link = self.dl / "_beets_missing_import"
        if not _link_dir(real_target, link):
            self.skipTest("neither a symlink nor a junction can be created here")
        linked = link / "slskd-x"
        self.assertFalse(ls._app_managed_download_path(linked))
        deleted = []
        with mock.patch.object(imp.composite_workflows, "delete_file",
                               side_effect=lambda p: deleted.append(p)):
            self.assertFalse(imp._delete_staged_import_folder(str(linked), []))
        self.assertEqual(deleted, [])
        self.assertTrue(stage.is_dir())  # the real folder survives


class MoveModeVerifyFailKeepsReviewRowTests(unittest.TestCase):
    """#455 item 4: a kept-album verification failure is terminal, so the Review
    row survives even after a MOVE emptied the source folder."""

    def test_new_verify_fail_codes_are_terminal_and_not_auto_resolved(self):
        for code in ("import_verify_failed", "membership_changed"):
            item = {"evidence": {"import_failure_code": code},
                    "path": "/dl/_beets_missing_import/gone", "suggestion": {}}
            self.assertTrue(prs._review_is_terminal_import_failure(item), code)
            # Terminal rows are never pruned by the no-audio / empty-folder path.
            self.assertFalse(prs._pending_review_item_is_resolved(item), code)

    def test_refuse_failed_import_stamps_a_terminal_code(self):
        captured = {}

        def _capture(folder, suggestion, reason, log, *, allow_existing=False, evidence=None):
            captured["evidence"] = evidence
            return True

        ctx = imp._ReimportContext(
            log=[], cancel_event=None, guess_artist="A", guess_album="B",
            queue_review_on_uncertain=True, light_confirm=False,
            manual_mbid_override=False, replace_existing_item_ids=[], forced_albumartist="")
        # Engine code already terminal -> kept as-is.
        with mock.patch.object(imp, "_queue_folder_for_manual_review", side_effect=_capture):
            with self.assertRaises(RuntimeError):
                imp._reimport_refuse_failed_import(
                    ctx, {"ok": False, "album_ids": [5], "code": "membership_changed",
                          "error": "changed"}, "/dl/_beets_missing_import/gone", "rel", 0)
        self.assertEqual(captured["evidence"], {"import_failure_code": "membership_changed"})

    def test_refuse_failed_import_falls_back_to_a_terminal_code(self):
        captured = {}

        def _capture(folder, suggestion, reason, log, *, allow_existing=False, evidence=None):
            captured["evidence"] = evidence
            return True

        ctx = imp._ReimportContext(
            log=[], cancel_event=None, guess_artist="A", guess_album="B",
            queue_review_on_uncertain=True, light_confirm=False,
            manual_mbid_override=False, replace_existing_item_ids=[], forced_albumartist="")
        # Album rows kept but NO engine code -> default terminal code (not a blank
        # that would let the moved-empty source auto-prune the row).
        with mock.patch.object(imp, "_queue_folder_for_manual_review", side_effect=_capture):
            with self.assertRaises(RuntimeError):
                imp._reimport_refuse_failed_import(
                    ctx, {"ok": False, "album_ids": [5], "error": "verify failed"},
                    "/dl/_beets_missing_import/gone", "rel", 0)
        code = (captured["evidence"] or {}).get("import_failure_code")
        self.assertIn(code, prs._TERMINAL_IMPORT_FAILURE_CODES)


if __name__ == "__main__":
    unittest.main()
