"""Starter Beets config written on a fresh install (issue #603).

``beets_embedded.write_starter_config_if_missing()`` is the one place the app
writes the user's ``config.yaml`` -- and only when none exists. Beets' config,
plugin registry and the stock web app are process-global, so (as in
``test_beets_embedded``) each scenario runs in a fresh interpreter against a
temporary BEETSDIR and a synthetic MUSIC_ROOT. No live data, no network.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# A fake secret planted in the environment: the writer must never copy it (or
# anything secret) into the generated file (issue #603 hard constraint).
FAKE_SECRET = "ACOUSTIDKEYsnyth0123456789abcdef"

DRIVER = r'''
import json, os, sys
from backend import beets_embedded
from beets import config

scenario = sys.argv[1]
target = os.fsdecode(config.user_config_path())
out = {"target": target}

if scenario == "existing":
    # Pre-create a sentinel config; the writer must leave it byte-for-byte.
    os.makedirs(os.path.dirname(target), exist_ok=True)
    sentinel = b"# my own beets config\nplugins: [inline]\n"
    with open(target, "wb") as f:
        f.write(sentinel)
    out["result"] = beets_embedded.write_starter_config_if_missing()
    out["bytes"] = open(target, "rb").read().decode("utf-8")
    out["unchanged"] = open(target, "rb").read() == sentinel

elif scenario == "idempotent":
    out["first"] = beets_embedded.write_starter_config_if_missing()
    first_bytes = open(target, "rb").read()
    out["second"] = beets_embedded.write_starter_config_if_missing()
    out["unchanged"] = open(target, "rb").read() == first_bytes
    out["text"] = first_bytes.decode("utf-8")

elif scenario == "config_missing_clears":
    beets_embedded.write_starter_config_if_missing()
    # Drive the REAL engine self-test (not a file-existence proxy): after the
    # write, the `config_missing` check must report ok. The live second-writer
    # probes are stubbed so status() does no network/proc scan in the test box.
    beets_embedded._separate_beets_address = lambda: ""
    beets_embedded._beet_commands = lambda: []
    beets_embedded.reset()
    st = beets_embedded.status()
    out["config_missing_checks"] = [c for c in st.get("checks", []) if c["code"] == "config_missing"]

elif scenario == "created_during_write":
    # A config.yaml that appears after the exists-check (the user, or a
    # second worker) must be kept byte-for-byte.
    import tempfile
    real_mkstemp = tempfile.mkstemp
    sentinel = b"# written meanwhile\nplugins: [inline]\n"

    def racing_mkstemp(*args, **kwargs):
        with open(target, "wb") as f:
            f.write(sentinel)
        return real_mkstemp(*args, **kwargs)
    tempfile.mkstemp = racing_mkstemp
    out["result"] = beets_embedded.write_starter_config_if_missing()
    out["unchanged"] = open(target, "rb").read() == sentinel
    out["leftovers"] = sorted(n for n in os.listdir(os.path.dirname(target)) if n.endswith(".tmp"))

elif scenario == "symlink_temp":
    # Pre-plant a symlink at the *old predictable* temp path, pointing at a
    # victim file. The hardened writer uses tempfile.mkstemp (unpredictable
    # name, O_EXCL), so it never touches that path; a revert to the predictable
    # `open(f"{target}.{pid}.tmp", "w")` would follow the symlink and truncate
    # the victim.
    os.makedirs(os.path.dirname(target), exist_ok=True)
    victim = os.path.join(os.path.dirname(target), "victim.blb")
    with open(victim, "w") as f:
        f.write("VICTIM")
    old_predictable = f"{target}.{os.getpid()}.tmp"
    os.symlink(victim, old_predictable)
    out["result"] = beets_embedded.write_starter_config_if_missing()
    with open(victim) as f:
        out["victim_content"] = f.read()
    out["config_written"] = os.path.isfile(target)

elif scenario in ("starter_self_test", "no_metadata_source", "mb_disabled_plugins", "mb_enabled_no",
                  "disabled_plugins_invalid", "disabled_plugins_invalid_mb_enabled"):
    # WB-01 Q1b-D01: drive the REAL engine self-test against the written
    # starter config (or a hand-made one without musicbrainz) and report
    # which Beets metadata sources actually loaded.
    hand_made = {
        "no_metadata_source": "plugins:\n  - web\n  - webmanager\n  - fetchart\n",
        "mb_disabled_plugins": "plugins: [musicbrainz, web]\ndisabled_plugins: [musicbrainz]\n",
        "mb_enabled_no": "plugins: [web]\nmusicbrainz:\n  enabled: no\n",
        "disabled_plugins_invalid": "plugins: [musicbrainz, fetchart]\ndisabled_plugins: true\n",
        "disabled_plugins_invalid_mb_enabled": ("plugins: [fetchart]\ndisabled_plugins: true\n"
                                                "musicbrainz:\n  enabled: yes\n"),
    }
    if scenario in hand_made:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            f.write("directory: %s\nlibrary: %s\n%s"
                    % (os.environ["MUSIC_ROOT"], os.path.join(os.path.dirname(target), "musiclibrary.blb"),
                       hand_made[scenario]))
    else:
        beets_embedded.write_starter_config_if_missing()
    beets_embedded._separate_beets_address = lambda: ""
    beets_embedded._beet_commands = lambda: []
    beets_embedded.reset()
    st = beets_embedded.status()
    from beets.metadata_plugins import find_metadata_source_plugins
    out["metadata_sources"] = sorted(p.name for p in find_metadata_source_plugins())
    out["loaded_plugins"] = st.get("loaded_plugins")
    out["source_checks"] = [c for c in st.get("checks", []) if c["code"] == "musicbrainz_not_loaded"]
    out["public_codes"] = beets_embedded.public_status()["codes"]
    out["config_checks"] = [c for c in st.get("checks", []) if c["code"] == "config_invalid"]
    out["engine_ok"] = st.get("ok")
    try:
        lib = beets_embedded.engine().lib
        out["library_items"] = len(list(lib.items()))
    except Exception as exc:
        out["library_error"] = type(exc).__name__

else:  # "fresh"
    out["result"] = beets_embedded.write_starter_config_if_missing()
    out["exists"] = os.path.isfile(target)
    out["text"] = open(target, "r", encoding="utf-8").read()
    out["mode"] = oct(os.stat(target).st_mode & 0o777)

print(json.dumps(out, default=str))
'''


def _run(scenario, beetsdir, music_root):
    env = dict(os.environ)
    env["BEETSDIR"] = str(beetsdir)
    env["MUSIC_ROOT"] = str(music_root)
    env["ACOUSTID_API_KEY"] = FAKE_SECRET  # must not leak into the file
    env.pop("PYTHONPATH", None)
    proc = subprocess.run(
        [sys.executable, "-c", DRIVER, scenario],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, f"driver failed:\n{proc.stdout}\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


class StarterConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.beetsdir = Path(self.tmp.name) / "config"
        self.music = Path(self.tmp.name) / "music"
        self.music.mkdir(parents=True)
        self.addCleanup(self.tmp.cleanup)

    def test_writes_starter_when_absent(self):
        import yaml
        res = _run("fresh", self.beetsdir, self.music)
        self.assertEqual(res["result"], res["target"])
        self.assertTrue(res["exists"])
        doc = yaml.safe_load(res["text"])  # must be valid YAML beets can read
        self.assertEqual(doc["directory"], str(self.music))
        self.assertEqual(doc["library"], str(self.beetsdir / "musiclibrary.blb"))
        self.assertEqual(doc["plugins"], ["musicbrainz", "web", "webmanager", "chroma", "fetchart", "embedart"])
        self.assertEqual(doc["import"],
                         {"write": True, "copy": True, "resume": "ask", "duplicate_action": "skip"})
        # Header comments survive (they explain the file is the user's to edit).
        self.assertIn("created by Beets Web Manager", res["text"])
        self.assertIn("managed by Web Manager", res["text"])

    def test_never_overwrites_existing_config(self):
        res = _run("existing", self.beetsdir, self.music)
        self.assertIsNone(res["result"])
        self.assertTrue(res["unchanged"])
        self.assertIn("inline", res["bytes"])  # the user's content, untouched

    def test_config_created_during_the_write_is_kept(self):
        # #892 review 5: the exists-check is not the publish; a file that
        # appears in between must not be replaced.
        res = _run("created_during_write", self.beetsdir, self.music)
        self.assertIsNone(res["result"])
        self.assertTrue(res["unchanged"])
        self.assertEqual(res["leftovers"], [])

    def test_output_contains_no_secret(self):
        res = _run("fresh", self.beetsdir, self.music)
        self.assertNotIn(FAKE_SECRET, res["text"])
        self.assertNotIn("ACOUSTID_API_KEY", res["text"])

    def test_idempotent_second_run_is_a_noop(self):
        res = _run("idempotent", self.beetsdir, self.music)
        self.assertEqual(res["first"], res["target"])
        self.assertIsNone(res["second"])
        self.assertTrue(res["unchanged"])

    @unittest.skipUnless(os.name == "posix", "POSIX file-mode semantics")
    def test_written_config_has_0644_mode(self):
        # #826: the mode is set via os.fchmod on the open fd (before close),
        # not os.chmod on the pathname -- the result is still 0644.
        res = _run("fresh", self.beetsdir, self.music)
        self.assertEqual(res["mode"], oct(0o644))

    @unittest.skipUnless(os.name == "posix", "symlink pre-planting needs POSIX")
    def test_temp_file_is_not_a_predictable_symlink_target(self):
        # A symlink planted at the predictable old temp path must not be
        # followed/truncated: mkstemp picks an unpredictable O_EXCL name.
        res = _run("symlink_temp", self.beetsdir, self.music)
        self.assertEqual(res["victim_content"], "VICTIM")  # not truncated/overwritten
        self.assertTrue(res["config_written"])  # the real config still got written

    def test_config_missing_clears_after_write(self):
        # The engine's own self-test must stop emitting the config_missing
        # warning once the starter config exists (real check path, not a proxy).
        res = _run("config_missing_clears", self.beetsdir, self.music)
        checks = res["config_missing_checks"]
        self.assertEqual(len(checks), 1, f"expected one config_missing check, got {checks}")
        self.assertTrue(checks[0]["ok"], f"config_missing still failing after write: {checks[0]}")

    def test_starter_config_loads_musicbrainz_as_a_metadata_source(self):
        # WB-01 Q1b-D01: since Beets 2.4 MusicBrainz is a plugin; a starter
        # config without it left embedded Beets with no metadata source, so
        # every import found zero candidates while health said OK.
        res = _run("starter_self_test", self.beetsdir, self.music)
        self.assertIn("musicbrainz", res["loaded_plugins"])
        self.assertIn("musicbrainz", res["metadata_sources"])
        self.assertEqual(len(res["source_checks"]), 1, res["source_checks"])
        self.assertTrue(res["source_checks"][0]["ok"], res["source_checks"][0])
        self.assertNotIn("musicbrainz_not_loaded", res["public_codes"])

    def test_config_without_musicbrainz_is_flagged_by_the_self_test(self):
        # WB-01 Q1b-D02: the problem must be visible in /api/health's codes.
        res = _run("no_metadata_source", self.beetsdir, self.music)
        self.assertEqual(res["metadata_sources"], [])
        self.assertEqual(len(res["source_checks"]), 1, res["source_checks"])
        check = res["source_checks"][0]
        self.assertFalse(check["ok"])
        self.assertEqual(check["severity"], "warning")  # library browsing still works
        self.assertIn("musicbrainz", check["message"])
        self.assertIn("musicbrainz_not_loaded", res["public_codes"])
        self.assertIn("Add `musicbrainz` to `plugins:`", check["message"])

    def test_self_test_names_disabled_plugins_as_the_cause(self):
        # QA N2: listed but switched off by disabled_plugins: say to remove that.
        res = _run("mb_disabled_plugins", self.beetsdir, self.music)
        check = res["source_checks"][0]
        self.assertFalse(check["ok"])
        self.assertIn("Remove `musicbrainz` from `disabled_plugins:`", check["message"])

    def test_self_test_names_musicbrainz_enabled_no_as_the_cause(self):
        # QA N2: the deprecated `musicbrainz.enabled: no` switches it off.
        res = _run("mb_enabled_no", self.beetsdir, self.music)
        check = res["source_checks"][0]
        self.assertFalse(check["ok"])
        self.assertIn("musicbrainz.enabled: no", check["message"])


    def test_invalid_disabled_plugins_keeps_the_engine_up(self):
        # #892 review 2: `disabled_plugins: true` raised inside start() and
        # gave engine_start_failed (/health/ready 503). The library must open;
        # health says config_invalid; no listed plugin is loaded on a guess.
        res = _run("disabled_plugins_invalid", self.beetsdir, self.music)
        self.assertNotIn("engine_start_failed", res["public_codes"])
        self.assertTrue(res["engine_ok"], res)
        self.assertEqual(res.get("library_items"), 0, res)
        self.assertIn("config_invalid", res["public_codes"])
        bad = [c for c in res["config_checks"] if not c["ok"]]
        self.assertEqual(len(bad), 1, res["config_checks"])
        self.assertEqual(bad[0]["severity"], "warning")
        self.assertIn("disabled_plugins", bad[0]["message"])
        self.assertNotIn("fetchart", res["loaded_plugins"])
        self.assertIn("Make `disabled_plugins:` a list", res["source_checks"][0]["message"])

    def test_invalid_disabled_plugins_loads_only_the_required_plugins(self):
        # #892 QA R6: Beets force-enables musicbrainz for the deprecated
        # `musicbrainz.enabled: yes`; with an invalid disabled_plugins the
        # engine still loads only the required plugins, as the message says.
        res = _run("disabled_plugins_invalid_mb_enabled", self.beetsdir, self.music)
        self.assertTrue(res["engine_ok"], res)
        self.assertEqual(sorted(res["loaded_plugins"]), ["web", "webmanager"], res)
        self.assertEqual(res["metadata_sources"], [], res)
        self.assertIn("only Web Manager's required plugins were loaded",
                      [c for c in res["config_checks"] if not c["ok"]][0]["message"])


class WriteNewFileTests(unittest.TestCase):
    """#892 security F4: the O_EXCL fallback must not leave a short config.yaml."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.target = os.path.join(tmp.name, "config.yaml")

    def test_failed_write_removes_the_file_it_created(self):
        from unittest import mock
        from backend.beets_embedded import _write_new_file
        with mock.patch("os.write", side_effect=OSError("disk full")), self.assertRaises(OSError):
            _write_new_file(self.target, "plugins: [musicbrainz]\n")
        self.assertFalse(os.path.exists(self.target))

    def test_never_replaces_an_existing_file(self):
        from backend.beets_embedded import _write_new_file
        with open(self.target, "w", encoding="utf-8") as f:
            f.write("mine\n")
        with self.assertRaises(FileExistsError):
            _write_new_file(self.target, "plugins: [musicbrainz]\n")
        with open(self.target, encoding="utf-8") as f:
            self.assertEqual(f.read(), "mine\n")

    def test_writes_the_whole_body(self):
        from backend.beets_embedded import _write_new_file
        _write_new_file(self.target, "plugins: [musicbrainz]\n")
        with open(self.target, encoding="utf-8") as f:
            self.assertEqual(f.read(), "plugins: [musicbrainz]\n")


if __name__ == "__main__":
    unittest.main()
