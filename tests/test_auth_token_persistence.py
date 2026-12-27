"""Tests verifying authentication token file path defaults and atomic persistence."""
import contextlib
import io
import logging
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock
try:  # ARCH-001: app.py module family (works under discovery and tests.<module> runs)
    from _app_ast_cache import app_family_source  # noqa: E402
except ImportError:  # pragma: no cover
    from tests._app_ast_cache import app_family_source  # noqa: E402
try:  # ARCH-001: patch app.py and the modules extracted from it
    from _app_family import patch_app_family  # noqa: E402
except ImportError:  # pragma: no cover
    from tests._app_family import patch_app_family  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
APP_SOURCE = app_family_source()


class AuthTokenPersistenceTests(unittest.TestCase):
    def test_auth_token_file_default_is_web_manager_data(self):
        """Default BEETS_WEB_AUTH_TOKEN_FILE must be /web-manager-data/.auth_token."""
        self.assertIn('/web-manager-data/.auth_token', APP_SOURCE)
        self.assertNotIn('/config/.auth_token', APP_SOURCE)

    def test_persist_generated_auth_token_writes_atomically_with_permissions(self):
        import app as app_module

        with tempfile.TemporaryDirectory() as tmpdir:
            token_file = Path(tmpdir) / "subfolder" / ".auth_token"
            with patch_app_family(app_module, "WEB_MANAGER_DATA_DIR", Path(tmpdir)), patch_app_family(app_module, "_GENERATED_AUTH_TOKEN_FILE", token_file):
                test_token = "a_test_token_with_32_characters_minimum_entropy_12345"
                app_module._persist_generated_auth_token(test_token)

                self.assertTrue(token_file.exists())
                self.assertEqual(token_file.read_text(encoding="utf-8").strip(), test_token)

    @unittest.skipIf(os.name == "nt", "POSIX permission bits are not enforced on Windows")
    def test_persist_generated_auth_token_sets_0600_permissions(self):
        import app as app_module

        with tempfile.TemporaryDirectory() as tmpdir:
            token_file = Path(tmpdir) / ".auth_token"
            with patch_app_family(app_module, "WEB_MANAGER_DATA_DIR", Path(tmpdir)), patch_app_family(app_module, "_GENERATED_AUTH_TOKEN_FILE", token_file):
                app_module._persist_generated_auth_token("a_test_token_with_32_characters_minimum_entropy")
                mode = stat.S_IMODE(token_file.stat().st_mode)
                self.assertEqual(mode, 0o600)

    def test_persist_generated_auth_token_cleans_up_temp_file_on_failure(self):
        """A failed fsync must not leave an orphaned or partially written temp file."""
        import app as app_module

        with tempfile.TemporaryDirectory() as tmpdir:
            token_file = Path(tmpdir) / ".auth_token"
            with patch_app_family(app_module, "WEB_MANAGER_DATA_DIR", Path(tmpdir)), patch_app_family(app_module, "_GENERATED_AUTH_TOKEN_FILE", token_file), \
                 mock.patch("os.fsync", side_effect=OSError("disk full")):
                app_module._persist_generated_auth_token("a_test_token_with_32_characters_minimum_entropy")

            self.assertFalse(token_file.exists())
            leftovers = list(Path(tmpdir).glob(".auth_token.tmp.*"))
            self.assertEqual(leftovers, [], f"orphaned temp token file(s) left behind: {leftovers}")

    def test_persist_generated_auth_token_does_not_corrupt_existing_token_on_failure(self):
        """An interrupted persist attempt must not touch a previously persisted token."""
        import app as app_module

        with tempfile.TemporaryDirectory() as tmpdir:
            token_file = Path(tmpdir) / ".auth_token"
            original_token = "original_token_value_32_chars_long_entropy_test_string"
            token_file.write_text(original_token, encoding="utf-8")

            with patch_app_family(app_module, "WEB_MANAGER_DATA_DIR", Path(tmpdir)), patch_app_family(app_module, "_GENERATED_AUTH_TOKEN_FILE", token_file), \
                 mock.patch("os.fsync", side_effect=OSError("disk full")):
                app_module._persist_generated_auth_token("a_new_token_that_should_never_land_on_disk")

            self.assertEqual(token_file.read_text(encoding="utf-8"), original_token)

    def test_bootstrap_token_reuses_existing_file_on_restart(self):
        import app as app_module

        with tempfile.TemporaryDirectory() as tmpdir:
            token_file = Path(tmpdir) / ".auth_token"
            existing_token = "existing_token_value_32_chars_long_entropy_test_string"
            token_file.write_text(existing_token, encoding="utf-8")

            # BEETS_WEB_AUTH_DISABLED explicitly reset to "0": under
            # `python -m unittest discover`, test_ai_batch_retry_race.py sets
            # it to "1" at module-import time and only reverts via
            # addModuleCleanup (see that file's own setUpModule docstring for
            # the same pre-existing, already-documented full-suite-order
            # issue) -- without this, a full-suite run can see this test's
            # bootstrap call short-circuit at _security_auth_disabled() and
            # never reach the reuse-existing-token logic under test.
            with mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_TOKEN": "", "BEETS_WEB_PASSWORD": "", "BEETS_WEB_AUTH_DISABLED": "0"}, clear=False), \
                 patch_app_family(app_module, "WEB_MANAGER_DATA_DIR", Path(tmpdir)), patch_app_family(app_module, "_GENERATED_AUTH_TOKEN_FILE", token_file):
                app_module._bootstrap_auth_token_if_missing()
                self.assertEqual(os.environ.get("BEETS_WEB_AUTH_TOKEN"), existing_token)

    @unittest.skipIf(os.name == "nt", "POSIX permission bits are not enforced on Windows")
    def test_bootstrap_self_heals_wrong_mode_on_existing_token_file(self):
        """A real deployment was found live with .auth_token at mode 0700
        instead of 0600 -- a file created before WebManagerConfigStore's
        write-time chmod existed, and never rewritten since (reusing an
        existing valid token never calls save_text() again). Bootstrapping
        against that same file on any subsequent restart/recreation must
        correct its mode in place, without regenerating or rewriting the
        token itself."""
        import app as app_module

        with tempfile.TemporaryDirectory() as tmpdir:
            token_file = Path(tmpdir) / ".auth_token"
            existing_token = "existing_token_value_32_chars_long_entropy_test_string"
            token_file.write_text(existing_token, encoding="utf-8")
            os.chmod(token_file, 0o700)
            self.assertEqual(stat.S_IMODE(token_file.stat().st_mode), 0o700)

            with mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_TOKEN": "", "BEETS_WEB_PASSWORD": "", "BEETS_WEB_AUTH_DISABLED": "0"}, clear=False), \
                 patch_app_family(app_module, "WEB_MANAGER_DATA_DIR", Path(tmpdir)), patch_app_family(app_module, "_GENERATED_AUTH_TOKEN_FILE", token_file):
                app_module._bootstrap_auth_token_if_missing()
                # Must read inside the patch scope: mock.patch.dict restores
                # os.environ's prior BEETS_WEB_AUTH_TOKEN value on exit, which
                # would otherwise mask what the bootstrap call actually set.
                self.assertEqual(os.environ.get("BEETS_WEB_AUTH_TOKEN"), existing_token)

            self.assertEqual(token_file.read_text(encoding="utf-8"), existing_token)
            self.assertEqual(stat.S_IMODE(token_file.stat().st_mode), 0o600)

    @unittest.skipIf(os.name == "nt", "POSIX permission bits are not enforced on Windows")
    def test_ensure_secret_file_mode_corrects_drifted_mode(self):
        import app as app_module

        with tempfile.TemporaryDirectory() as tmpdir:
            f = Path(tmpdir) / "secret"
            f.write_text("x", encoding="utf-8")
            os.chmod(f, 0o755)
            app_module._ensure_secret_file_mode(f)
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)

    @unittest.skipIf(os.name == "nt", "POSIX permission bits are not enforced on Windows")
    def test_ensure_secret_file_mode_is_a_noop_when_already_correct(self):
        """Must not raise or touch a file that already has the correct mode
        (e.g. a missing/inaccessible path is tolerated, not fatal)."""
        import app as app_module

        with tempfile.TemporaryDirectory() as tmpdir:
            f = Path(tmpdir) / "secret"
            f.write_text("x", encoding="utf-8")
            os.chmod(f, 0o600)
            app_module._ensure_secret_file_mode(f)
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
            # A missing file must not raise.
            app_module._ensure_secret_file_mode(Path(tmpdir) / "does-not-exist")


_MARKER_TOKEN = "MARKER-TOKEN-do-not-leak-1234567890123456789012345"


class _CapturingLogHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


@contextlib.contextmanager
def _capture_everything():
    """Captures stdout, stderr, and every log record emitted through the
    root logger (app.logger propagates to it) during the block."""
    out, err = io.StringIO(), io.StringIO()
    handler = _CapturingLogHandler()
    root_logger = logging.getLogger()
    root_logger.addHandler(handler)
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            yield out, err, handler.messages
    finally:
        root_logger.removeHandler(handler)


class BootstrapTokenNeverLeaksTests(unittest.TestCase):
    """Covers the no-leak / fail-closed contract for _bootstrap_auth_token_if_missing():
    the generated token must never appear in stdout, stderr, or logs, under
    either a successful or a failed persistence attempt."""

    def setUp(self):
        # BEETS_WEB_AUTH_DISABLED explicitly reset to "0": see the identical
        # note in test_bootstrap_token_reuses_existing_file_on_restart above
        # -- test_ai_batch_retry_race.py leaks "1" into os.environ at
        # module-import time under a full-suite `unittest discover` run,
        # which would otherwise make _bootstrap_auth_token_if_missing()
        # short-circuit before reaching any of the behavior under test here.
        self.env_patcher = mock.patch.dict(
            os.environ, {"BEETS_WEB_AUTH_TOKEN": "", "BEETS_WEB_PASSWORD": "", "BEETS_WEB_AUTH_DISABLED": "0"}, clear=False,
        )
        self.env_patcher.start()
        self.addCleanup(self.env_patcher.stop)

    def test_generated_token_absent_from_stdout_stderr_and_logs_on_success(self):
        import app as app_module

        with tempfile.TemporaryDirectory() as tmpdir:
            token_file = Path(tmpdir) / ".auth_token"
            with patch_app_family(app_module, "WEB_MANAGER_DATA_DIR", Path(tmpdir)), patch_app_family(app_module, "_GENERATED_AUTH_TOKEN_FILE", token_file), \
                 patch_app_family(app_module, "generate_secure_auth_token", return_value=_MARKER_TOKEN), \
                 _capture_everything() as (out, err, log_messages):
                app_module._bootstrap_auth_token_if_missing()

            self.assertEqual(os.environ.get("BEETS_WEB_AUTH_TOKEN"), _MARKER_TOKEN)
            # #284: root cannot read /web-manager-data under the shipped cap_drop.
            self.assertIn("docker exec -u <PUID>:<PGID>", out.getvalue())
            self.assertNotIn(_MARKER_TOKEN, out.getvalue())
            self.assertNotIn(_MARKER_TOKEN, err.getvalue())
            self.assertTrue(all(_MARKER_TOKEN not in m for m in log_messages))
            # The persisted file legitimately contains it -- that's the
            # intended retrieval mechanism, not a leak.
            self.assertEqual(token_file.read_text(encoding="utf-8"), _MARKER_TOKEN)

    def test_generated_token_absent_everywhere_when_persistence_fails_and_startup_fails_closed(self):
        import app as app_module

        with tempfile.TemporaryDirectory() as tmpdir:
            token_file = Path(tmpdir) / ".auth_token"
            with patch_app_family(app_module, "WEB_MANAGER_DATA_DIR", Path(tmpdir)), patch_app_family(app_module, "_GENERATED_AUTH_TOKEN_FILE", token_file), \
                 patch_app_family(app_module, "generate_secure_auth_token", return_value=_MARKER_TOKEN), \
                 mock.patch("os.fsync", side_effect=OSError("disk full")), \
                 _capture_everything() as (out, err, log_messages):
                with self.assertRaises(RuntimeError) as ctx:
                    app_module._bootstrap_auth_token_if_missing()

            self.assertNotIn(_MARKER_TOKEN, str(ctx.exception))
            self.assertNotIn(_MARKER_TOKEN, out.getvalue())
            self.assertNotIn(_MARKER_TOKEN, err.getvalue())
            self.assertTrue(all(_MARKER_TOKEN not in m for m in log_messages))
            self.assertFalse(token_file.exists())
            leftovers = list(Path(tmpdir).glob(".auth_token.tmp.*"))
            self.assertEqual(leftovers, [], f"orphaned temp token file(s) left behind: {leftovers}")

    def test_startup_is_deterministic_when_token_directory_is_unwritable(self):
        """Simulates an unwritable /web-manager-data mount: the same failure
        (RuntimeError, no leaked token) must occur every time, not just on
        first attempt."""
        import app as app_module

        with tempfile.TemporaryDirectory() as tmpdir:
            unwritable_target = Path(tmpdir) / "not-a-real-dir" / ".auth_token"
            with patch_app_family(app_module, "WEB_MANAGER_DATA_DIR", Path(tmpdir)), patch_app_family(app_module, "_GENERATED_AUTH_TOKEN_FILE", unwritable_target), \
                 patch_app_family(app_module, "generate_secure_auth_token", return_value=_MARKER_TOKEN), \
                 mock.patch.object(Path, "mkdir", side_effect=PermissionError("read-only mount")):
                for _ in range(2):
                    with _capture_everything() as (out, err, log_messages):
                        with self.assertRaises(RuntimeError):
                            app_module._bootstrap_auth_token_if_missing()
                    self.assertNotIn(_MARKER_TOKEN, out.getvalue())
                    self.assertNotIn(_MARKER_TOKEN, err.getvalue())
                    self.assertTrue(all(_MARKER_TOKEN not in m for m in log_messages))


if __name__ == "__main__":
    unittest.main()
