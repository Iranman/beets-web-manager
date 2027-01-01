import unittest
from pathlib import Path
try:  # ARCH-001: app.py module family (works under discovery and tests.<module> runs)
    from _app_ast_cache import app_family_source  # noqa: E402
except ImportError:  # pragma: no cover
    from tests._app_ast_cache import app_family_source  # noqa: E402


ROOT = Path(__file__).resolve().parents[1]
APP_SOURCE = app_family_source()
JOBS_SOURCE = (ROOT / "frontend" / "src" / "views" / "Jobs.tsx").read_text(encoding="utf-8")
CLIENT_SOURCE = (ROOT / "frontend" / "src" / "api" / "client.ts").read_text(encoding="utf-8")


class ArtworkRebuildTests(unittest.TestCase):
    def test_full_rebuild_endpoint_requires_confirmation(self):
        self.assertIn('@app.post("/api/rebuild-album-art")', APP_SOURCE)
        self.assertIn('Confirmation is required before rebuilding album art', APP_SOURCE)
        self.assertIn('metadata={"type": "album-art-rebuild", "mode": "full_rebuild"}', APP_SOURCE)

    def test_rebuild_replaces_through_the_caa_transaction_only(self):
        # The pre-fetch "quarantine" ran fetchart+embedart (#1060) and its
        # trash folder / restored count were never real.
        for gone in ('def _album_art_quarantine_current', 'def _album_art_restore_quarantine',
                     'album-art-rebuild-trash', 'restored_current_art', 'trash_root=trash_root'):
            self.assertNotIn(gone, APP_SOURCE)
        self.assertIn('force: bool = False', APP_SOURCE)
        self.assertIn('force=True)', APP_SOURCE)
        self.assertIn('quarantine_art_id', APP_SOURCE)
        self.assertIn('confirmed fresh art', APP_SOURCE)

    def test_frontend_exposes_confirmed_full_rebuild_action(self):
        self.assertIn('rebuildAlbumArt', CLIENT_SOURCE)
        self.assertIn("/api/rebuild-album-art", CLIENT_SOURCE)
        self.assertIn("jsonRequest('POST', { confirmed: true })", CLIENT_SOURCE)
        self.assertIn("label: 'Full rebuild'", JOBS_SOURCE)
        self.assertIn("dangerous: true", JOBS_SOURCE)
        self.assertIn("Rebuild album art for the entire library?", JOBS_SOURCE)
        self.assertIn("'full-rebuild': rebuildAlbumArt", JOBS_SOURCE)


if __name__ == "__main__":
    unittest.main()