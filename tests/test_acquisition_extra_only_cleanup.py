from pathlib import Path
import unittest
try:  # ARCH-001: app.py module family (works under discovery and tests.<module> runs)
    from _app_ast_cache import app_family_source  # noqa: E402
except ImportError:  # pragma: no cover
    from tests._app_ast_cache import app_family_source  # noqa: E402


APP_SOURCE = Path(__file__).resolve().parents[1] / "app.py"


class AcquisitionExtraOnlyCleanupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = app_family_source()

    def test_extra_only_complete_albums_are_not_download_candidates(self):
        self.assertIn("def _acq_is_extra_only_complete", self.source)
        self.assertIn("def _acq_is_leftover_only_complete", self.source)
        self.assertIn("if _acq_is_extra_only_complete(album) or _acq_is_leftover_only_complete(album):\n        return 0", self.source)
        self.assertIn('"extra_only_complete": extra_only_complete', self.source)
        self.assertIn('"leftover_only_complete": leftover_only_complete', self.source)
        self.assertIn('health.get("extra_only_complete") or health.get("leftover_only_complete")', self.source)

    def test_complete_local_albums_suppress_lidarr_wanted_rows(self):
        self.assertIn("complete_local_by_identity", self.source)
        self.assertIn("complete_local_by_text", self.source)
        self.assertIn("def _acq_locally_satisfies_wanted", self.source)
        # IA-07: text fallback refuses a different release group; behavior is in
        # tests/test_integrations_reliability.AcquisitionQueueIdentityTests.
        # A complete album hides the row only when it covers Lidarr's selected
        # release (tests/test_find_music_absent_disc).
        self.assertIn("complete = complete_local_by_identity.get(identity) or _text_fallback(complete_local_by_text, fallback, rgid)", self.source)
        self.assertIn("widened = None if lidarr_rows_cached else _acq_widen_to_wanted(complete, wanted)\n                if widened is None:\n                    hidden[\"in_library\"] += 1\n                    continue", self.source)

    def test_expected_count_uses_representative_tracktotal(self):
        self.assertIn("def _representative_tracktotal", self.source)
        self.assertIn("top_count = max(counts.values())", self.source)
        self.assertIn("per_disc.setdefault(disc, []).append(track_total)", self.source)
        self.assertIn("per_disc.setdefault(disc, []).append(total)", self.source)


if __name__ == "__main__":
    unittest.main()
