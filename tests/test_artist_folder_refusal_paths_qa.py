"""QA regressions for PR #938: the honest-preview changes must only quiet the
unsupported-mode refusal, not other refusals or the supported path."""
import unittest
from unittest import mock

from backend import library_service as ls
from tests.test_artist_folder_honest_preview import A, B, ROOT

class SupportedMergeDryRunTests(unittest.TestCase):
    def test_per_file_lines_return_when_changes_are_supported(self):
        group = {"key": "celia", "canonical": {"path": str(A), "name": A.name},
                 "sources": [{"path": str(B), "name": B.name}], "musicbrainz": {}}
        seen = {}

        def fake_merge(src, dst, *, dry_run, log, moves, verbose_files=True, **_):
            seen["verbose_files"] = verbose_files
            moves.append((src / "01.flac", dst / "01.flac"))

        log = []
        with mock.patch.object(ls.composite_workflows, "ARTIST_FOLDER_CHANGES_SUPPORTED", True), \
                mock.patch.object(ls, "_artist_folder_repair_root", return_value=(ROOT, "")), \
                mock.patch.object(ls, "_scan_artist_folder_groups", return_value=[group]), \
                mock.patch.object(ls, "_artist_folder_fingerprint_confirms", return_value=True), \
                mock.patch.object(ls, "_merge_artist_dir_contents", side_effect=fake_merge):
            ls._apply_artist_folder_groups(str(ROOT), None, True, log)
        self.assertIs(seen["verbose_files"], True)
        self.assertIn(f"  Merge folder: {B.name} -> {A.name}", log)
        self.assertNotIn("Not applied", "\n".join(log))


if __name__ == "__main__":
    unittest.main()
