"""CodeQL Finding F disposition evidence: py/path-injection (HIGH x3) on
backend/import_reconciliation_service.py `_remaining_audio_files` --
`source.is_file()`, `source.is_dir()`, and `os.walk(source)`.

Disposition: MODELING FALSE POSITIVE (barrier intact, documented here).

`source` is the return value of `_resolve_import_review_source_path()`, the
Import Review containment barrier every sibling helper routes through
(see tests/test_codeql_repowide_closure_import_review_preview.py). That barrier,
before returning a path:
  * rejects non-absolute / `..` / encoded / NUL / backslash paths
    (`_import_review_path_text_error`),
  * rejects any path not lexically under an approved Import Review root,
  * rejects symlink components and a symlinked leaf,
  * `.resolve()`s and RE-checks `_path_is_under(resolved, root_resolved)`.

So the three flagged sinks only ever run on a path proven to be inside an
approved root. The alerts appeared only because #851 replaced `rglob` (which
CodeQL does not model as a filesystem sink) with `os.walk` (which it does) to
fix a deletion-safety bug (rglob silently swallows per-directory OSErrors); the
underlying `source` is identical and equally contained in both versions. CodeQL
does not track the barrier across the `_resolve_import_review_source_path`
return, hence the false positive.

This test is the regression guard for that disposition: it proves the barrier
GATES the sinks -- an out-of-root or traversal `folder_path` is refused and the
sinks never touch it, while a legitimately in-root folder still enumerates. If a
future change lets an untrusted path reach the sinks, a case here fails. The
barrier must NOT be weakened to silence CodeQL; the owner dismisses the three
alerts with this justification.
"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import backend.import_reconciliation_service as irs
import backend.serializers as ser


class RemainingAudioFilesContainmentTests(unittest.TestCase):
    """Real tempdir Paths (not "/etc/passwd" literals) so containment is
    meaningful regardless of the host's is_absolute() semantics."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.music = root / "music"
        self.album = self.music / "album"
        self.album.mkdir(parents=True)
        (self.album / "01 - Track.flac").write_bytes(b"x")
        self.outside = root / "outside"
        self.outside.mkdir(parents=True)
        (self.outside / "secret.flac").write_bytes(b"x")
        patches = [
            mock.patch.object(ser, "MUSIC_ROOT", self.music),
            mock.patch.object(ser, "PLAYLIST_DOWNLOAD_ALLOWED_ROOTS", []),
            mock.patch.object(ser, "_DOWNLOADS_ROOTS", []),
            mock.patch.object(ser, "TORRENT_SOURCE_ROOTS", []),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_out_of_root_source_is_refused_before_the_sinks_run(self):
        # The barrier rejects it; os.walk/is_file/is_dir never see it.
        self.assertEqual(irs._remaining_audio_files(str(self.outside / "secret.flac")), [])
        self.assertEqual(irs._remaining_audio_files(str(self.outside)), [])

    def test_traversal_source_is_refused_before_the_sinks_run(self):
        self.assertEqual(
            irs._remaining_audio_files(str(self.album) + "/../../outside"), [])

    def test_in_root_source_still_enumerates_through_the_sinks(self):
        # The fix must not break the legitimate contained case.
        out = irs._remaining_audio_files(str(self.album))
        self.assertEqual([p.name for p in out], ["01 - Track.flac"])
        self.assertTrue(all(ser._path_is_under(p, self.music.resolve()) for p in out))


if __name__ == "__main__":
    unittest.main()
