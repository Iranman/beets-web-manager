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
import errno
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
import backend.serializers as ser


def _dir_perms_enforced(locked_dir: Path) -> bool:
    """True iff chmod 000 on ``locked_dir`` is actually enforced for this
    process (``os.listdir`` raises). It returns False in a privileged container
    (CAP_DAC_OVERRIDE bypasses DAC, as on the ``security`` CI job's runner),
    where the genuine EACCES the real-fs deletion-safety tests rely on never
    occurs -- there the test must skip, never spuriously fail. (The
    ``geteuid()==0`` guard only covers a literal root uid; a non-root process
    with CAP_DAC_OVERRIDE needs this behavioural probe too.)"""
    try:
        os.listdir(locked_dir)
        return False
    except OSError:
        return True


def _dir_traverse_enforced(child: Path) -> bool:
    """True iff traversing into ``child``'s parent is actually denied for this
    process (an ``lstat`` of ``child`` raises). This MIRRORS the resolver's
    per-component ``is_symlink`` probe, whose failing operation is an ``lstat``
    of a CHILD of the chmod-000 ancestor -- which needs the parent's
    SEARCH/traverse (x) bit, NOT read. A privileged container (e.g. the
    ``security`` CI runner) can deny READ while still PERMITTING traverse on a
    chmod-000 dir, so a read probe (``os.listdir``) would wrongly report
    "enforced" and the test would run where the resolver genuinely does not
    raise -> a spurious "OSError not raised" failure. Probe the SAME operation
    the test body relies on, and skip when traverse is permitted. Returns False
    in that privileged case (traverse allowed); True when the resolver will
    genuinely hit EACCES."""
    try:
        child.is_symlink()  # lstat(child): needs the (x) bit on child.parent
        return False
    except OSError:
        return True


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
                if not _dir_perms_enforced(locked):
                    self.skipTest("environment does not enforce directory permissions (privileged container)")
                with mock.patch.object(irs, "_resolve_import_review_source_path",
                                       return_value=(source, None)):
                    with self.assertRaises(OSError):
                        irs._remaining_audio_files(str(source))
            finally:
                os.chmod(locked, 0o755)  # so TemporaryDirectory can clean up

    @unittest.skipUnless(os.name == "posix", "needs POSIX chmod to make an ancestor untraversable")
    def test_resolver_propagates_a_genuine_ancestor_error_rather_than_pruning(self):
        # #455 resolver fail-closed hardening (follow-up to #851): a genuine
        # OSError on a path COMPONENT/ANCESTOR (EACCES on an untraversable
        # ancestor dir) was reported by _resolve_import_review_source_path as a
        # "symlink/invalid" validation refusal -> _remaining_audio_files returned
        # [] -> the Review row was pruned and the staged folder lost deletion
        # protection. It must PROPAGATE so the OSError-catching callers keep the
        # row. REAL untraversable ancestor (chmod 000), not a mock: proves the
        # resolver's OWN per-component is_symlink walk fails closed -- a different
        # code path from the os.walk scan the sibling test above covers.
        geteuid = getattr(os, "geteuid", None)
        if geteuid is not None and geteuid() == 0:
            self.skipTest("root bypasses chmod 000 directory permissions")
        with tempfile.TemporaryDirectory() as tmp:
            music = Path(tmp, "music")
            locked = music / "locked"
            album = locked / "album"
            album.mkdir(parents=True)
            (album / "only.flac").write_bytes(b"x")
            os.chmod(locked, 0o000)  # untraversable ancestor -> EACCES reaching album
            try:
                # Gate on TRAVERSE (the op this body relies on), not READ: the
                # resolver's failing step is an lstat of `album` (a child of
                # `locked`), which needs locked's (x) bit. A read probe
                # (os.listdir) would run this test on a container that denies
                # read but permits traverse, where the resolver correctly does
                # not raise -> spurious failure. See _dir_traverse_enforced.
                if not _dir_traverse_enforced(album):
                    self.skipTest("environment permits traverse on a chmod-000 ancestor "
                                  "(privileged container); the resolver genuinely does not raise")
                with mock.patch.object(ser, "MUSIC_ROOT", music), \
                        mock.patch.object(ser, "PLAYLIST_DOWNLOAD_ALLOWED_ROOTS", []), \
                        mock.patch.object(ser, "_DOWNLOADS_ROOTS", []), \
                        mock.patch.object(ser, "TORRENT_SOURCE_ROOTS", []):
                    # Control: the default (write-gate) resolver still REFUSES
                    # cleanly, never raises -- other callers are unchanged.
                    resolved, err = ser._resolve_import_review_source_path(
                        str(album), allow_music=True, expected_type=None, require_exists=True)
                    self.assertIsNone(resolved)
                    self.assertTrue(err)
                    # Deletion-safety path: the genuine ancestor error propagates
                    # so the row is kept, not pruned.
                    with self.assertRaises(OSError):
                        irs._remaining_audio_files(str(album))
            finally:
                os.chmod(locked, 0o755)  # so TemporaryDirectory can clean up

    def test_remaining_audio_files_propagates_a_mocked_ancestor_eacces(self):
        # Deterministic companion to the two real-fs tests above (which SKIP on
        # Windows and on a privileged container). This proves the fail-closed
        # PLUMBING platform-independently: a genuine OSError raised by the
        # resolver's per-component is_symlink probe (EACCES on an ancestor) must
        # PROPAGATE out of _remaining_audio_files -- so its OSError-catching
        # callers keep the row -- not be swallowed into [] (prune). It is a
        # belt-and-suspenders complement, NOT a replacement: a mock cannot catch
        # a pathlib swallow, which is why the real-fs tests remain authoritative.
        with tempfile.TemporaryDirectory() as tmp:
            music = Path(tmp, "music")
            album = music / "locked" / "album"
            album.mkdir(parents=True)
            (album / "only.flac").write_bytes(b"x")
            real_is_symlink = Path.is_symlink

            def fake_is_symlink(self):
                # Match by structure, not equality, so a tmpdir symlink (e.g.
                # macOS /var -> /private/var) in the resolved root does not miss.
                if self.name == "locked" and self.parent.name == "music":
                    raise OSError(errno.EACCES, "Permission denied")
                return real_is_symlink(self)

            with mock.patch.object(Path, "is_symlink", fake_is_symlink), \
                    mock.patch.object(ser, "MUSIC_ROOT", music), \
                    mock.patch.object(ser, "PLAYLIST_DOWNLOAD_ALLOWED_ROOTS", []), \
                    mock.patch.object(ser, "_DOWNLOADS_ROOTS", []), \
                    mock.patch.object(ser, "TORRENT_SOURCE_ROOTS", []):
                with self.assertRaises(OSError):
                    irs._remaining_audio_files(str(album))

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

    def test_malformed_queue_list_of_FALSY_scalars_fails_closed(self):
        # #455 (QA finding C): FALSY non-dict scalars ([null, false, 0, ""]) used
        # to slip past `(item or {}).get(...)` -> empty set -> fail OPEN (folder
        # judged unprotected). _pending_review_path_set must RAISE on any non-dict
        # element so the deletion guard falls back to `unknown` (keep).
        with self.assertRaises(TypeError):
            prs._pending_review_path_set([None, False, 0, ""])
        with tempfile.TemporaryDirectory() as tmp:
            folder = os.path.join(tmp, "album")
            store = Path(tmp, "pending.json")
            store.write_text(json.dumps([None, False, 0, ""]))
            with mock.patch.object(prs, "_AI_PENDING_FILE", store):
                self.assertTrue(   # unknown=True -> keep the folder (fail closed)
                    prs._pending_review_has_path_or_overlap(folder, unknown=True))
                self.assertFalse(  # unknown=False -> returns that value, no raise
                    prs._pending_review_has_path_or_overlap(folder, unknown=False))

    @unittest.skipUnless(os.name == "posix", "needs POSIX chmod to make a directory unreadable")
    def test_prune_path_keeps_row_when_only_audio_is_under_an_unreadable_subtree(self):
        # #455 (QA finding A): the QUEUE-LOAD PRUNE path's audio probe
        # (_pending_review_item_is_resolved -> _review_path_is_resolved ->
        # _review_folder_has_audio). A non-terminal remaining_files_review row
        # for a folder whose ONLY audio sits under a real chmod-000 subdir must
        # NOT be judged resolved (pre-fix: pathlib rglob silently drops the
        # locked dir -> "no audio" -> resolved -> row pruned -> staged folder
        # with audio loses its protection). REAL unreadable subtree, not a mock.
        geteuid = getattr(os, "geteuid", None)
        if geteuid is not None and geteuid() == 0:
            self.skipTest("root bypasses chmod 000 directory permissions")
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp, "album")
            locked = folder / "disc1"
            locked.mkdir(parents=True)
            (locked / "only.flac").write_bytes(b"x")  # the ONLY audio, under the locked dir
            os.chmod(locked, 0o000)
            item = {"status": "remaining_files_review", "path": str(folder), "suggestion": {}}
            try:
                # Isolate the no-audio branch: no library album linkage.
                with mock.patch.object(prs, "_library_album_ids_for_folder", return_value=[]):
                    self.assertTrue(prs._review_folder_has_audio(str(folder)))  # fail closed
                    self.assertFalse(prs._pending_review_item_is_resolved(item))  # row kept
            finally:
                os.chmod(locked, 0o755)  # so TemporaryDirectory can clean up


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

    def test_folder_import_refuse_failed_apply_stamps_a_terminal_code(self):
        # #455 (QA finding B): the PRIMARY folder-import apply path must also
        # stamp a terminal code on the kept-album Review row, or a MOVE-emptied
        # source auto-prunes it and orphans the album.
        captured = {}

        def _capture(folder, suggestion, reason, log, *, allow_existing=False, evidence=None):
            captured["evidence"] = evidence
            return True

        ctx = imp._FolderImportContext(
            log=[], cancel_event=None, folder_path="/dl/_beets_missing_import/gone",
            ai_suggestion={}, raw_mb_input="rel", input_looks_like_release_group=False,
            queue_review_on_uncertain=True, light_confirm=False, existing_album_id=0,
            wanted_tracks=[], source_is_library=False, selected_subset_import=False)
        with mock.patch.object(imp, "_queue_folder_for_manual_review", side_effect=_capture):
            with self.assertRaises(RuntimeError):
                imp._folder_import_refuse_failed_apply(
                    ctx, {"ok": False, "album_ids": [7], "error": "verify failed"},
                    "mbid", "rgid")
        self.assertEqual(captured["evidence"], {"import_failure_code": "import_verify_failed"})

    def test_folder_import_refuse_failed_apply_coerces_resource_busy(self):
        # #455 (QA finding D): a truthy-but-non-terminal engine code
        # (``resource_busy``, returned WITH album_ids) must still produce a
        # terminal row, not be kept verbatim.
        captured = {}

        def _capture(folder, suggestion, reason, log, *, allow_existing=False, evidence=None):
            captured["evidence"] = evidence
            return True

        ctx = imp._FolderImportContext(
            log=[], cancel_event=None, folder_path="/dl/_beets_missing_import/gone",
            ai_suggestion={}, raw_mb_input="rel", input_looks_like_release_group=False,
            queue_review_on_uncertain=True, light_confirm=False, existing_album_id=0,
            wanted_tracks=[], source_is_library=False, selected_subset_import=False)
        with mock.patch.object(imp, "_queue_folder_for_manual_review", side_effect=_capture):
            with self.assertRaises(RuntimeError):
                imp._folder_import_refuse_failed_apply(
                    ctx, {"ok": False, "album_ids": [7], "code": "resource_busy",
                          "error": "busy"}, "mbid", "rgid")
        code = (captured["evidence"] or {}).get("import_failure_code")
        self.assertIn(code, prs._TERMINAL_IMPORT_FAILURE_CODES)
        self.assertNotEqual(code, "resource_busy")

    def test_reimport_refuse_coerces_resource_busy_to_terminal(self):
        # #455 (QA finding D) on the reimport path: `code or default` kept the
        # non-terminal ``resource_busy`` verbatim; it must be coerced terminal.
        captured = {}

        def _capture(folder, suggestion, reason, log, *, allow_existing=False, evidence=None):
            captured["evidence"] = evidence
            return True

        ctx = imp._ReimportContext(
            log=[], cancel_event=None, guess_artist="A", guess_album="B",
            queue_review_on_uncertain=True, light_confirm=False,
            manual_mbid_override=False, replace_existing_item_ids=[], forced_albumartist="")
        with mock.patch.object(imp, "_queue_folder_for_manual_review", side_effect=_capture):
            with self.assertRaises(RuntimeError):
                imp._reimport_refuse_failed_import(
                    ctx, {"ok": False, "album_ids": [5], "code": "resource_busy",
                          "error": "busy"}, "/dl/_beets_missing_import/gone", "rel", 0)
        code = (captured["evidence"] or {}).get("import_failure_code")
        self.assertIn(code, prs._TERMINAL_IMPORT_FAILURE_CODES)
        self.assertNotEqual(code, "resource_busy")


if __name__ == "__main__":
    unittest.main()
