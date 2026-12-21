"""Unit tests for backend/config_manager.py."""

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from backend.config_manager import (
    ConfigCodeExecutionEditRefused,
    ConfigConflictError,
    ConfigError,
    ConfigValidationError,
    compute_revision,
    get_config,
    revert_config,
    save_config,
    validate_config_yaml,
)


class TestConfigManager(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.config_path = Path(self.tmpdir.name) / "config.yaml"

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_get_config_nonexistent(self):
        res = get_config(self.config_path)
        self.assertEqual(res["content"], "")
        self.assertEqual(res["revision"], compute_revision(""))
        self.assertFalse(res["has_backup"])
        self.assertIsNone(res["backup_ts"])

    def test_save_and_get_config(self):
        initial_yaml = "va_name: Various\nimport:\n  copy: yes\n"
        res = save_config(initial_yaml, config_path=self.config_path)
        self.assertTrue(res["ok"])
        self.assertTrue(res["backed_up"])
        self.assertEqual(res["revision"], compute_revision(initial_yaml))

        read_res = get_config(self.config_path)
        self.assertEqual(read_res["content"], initial_yaml)
        self.assertEqual(read_res["revision"], compute_revision(initial_yaml))

    def test_cas_conflict_protection(self):
        v1 = "va_name: v1\n"
        save_config(v1, config_path=self.config_path)
        rev1 = compute_revision(v1)

        # Update with wrong expected_revision
        with self.assertRaises(ConfigConflictError):
            save_config("va_name: v2\n", expected_revision="wrong_rev", config_path=self.config_path)

        # Update with correct expected_revision succeeds
        v2 = "va_name: v2\n"
        res2 = save_config(v2, expected_revision=rev1, config_path=self.config_path)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["revision"], compute_revision(v2))

    def test_invalid_yaml_rejection(self):
        with self.assertRaises(ConfigValidationError):
            save_config("invalid: [yaml: unclosed", config_path=self.config_path)

        with self.assertRaises(ConfigValidationError):
            save_config("   \n\n", config_path=self.config_path)

    def test_revert_config(self):
        v1 = "plugins: [web, webmanager]\n"
        save_config(v1, config_path=self.config_path)
        rev1 = compute_revision(v1)

        v2 = "plugins: [web, webmanager, fetchart]\n"
        save_config(v2, expected_revision=rev1, config_path=self.config_path)
        rev2 = compute_revision(v2)

        # Check that backup exists
        read_res = get_config(self.config_path)
        self.assertTrue(read_res["has_backup"])

        # Revert to backup with correct revision
        revert_res = revert_config(expected_revision=rev2, config_path=self.config_path)
        self.assertTrue(revert_res["ok"])
        self.assertEqual(revert_res["revision"], rev1)

        # Verify content is back to v1
        read_res_after = get_config(self.config_path)
        self.assertEqual(read_res_after["content"], v1)


class TestEmbeddedCodeExecutionEditGuard(unittest.TestCase):
    """ADR 0006: with Beets in-process, the browser editor may not change
    config keys that run code inside Web Manager."""

    BASE = "directory: /music\nplugins: [chroma]\n"

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.path = Path(self.tmpdir.name) / "config.yaml"

    def _save(self, stored, new):
        self.path.write_text(stored, encoding="utf-8")
        return save_config(new, expected_revision=compute_revision(stored), config_path=self.path)

    def _refused(self, stored, new):
        with self.assertRaises(ConfigCodeExecutionEditRefused) as ctx:
            self._save(stored, new)
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(self.path.read_text(encoding="utf-8"), stored)
        return str(ctx.exception)

    def test_refuses_hook_pluginpath_include_and_hook_plugin(self):
        for new in (
            self.BASE + "hook:\n  hooks:\n    - event: import\n      command: touch /tmp/x\n",
            self.BASE + "pluginpath: [/tmp/evil]\n",
            self.BASE + "include: [other.yaml]\n",
            "directory: /music\nplugins: chroma hook\n",
        ):
            with self.subTest(new=new):
                self.assertIn("Edit config.yaml directly", self._refused(self.BASE, new))

    def test_refuses_inline_expression_fields(self):
        msg = self._refused(self.BASE, "directory: /music\nplugins: [chroma, inline]\n"
                                       "item_fields:\n  x: '1'\n")
        self.assertIn("the inline plugin", msg)
        self.assertIn("item_fields.x", msg)
        # Even with inline already enabled, new expressions are refused.
        stored = "plugins: [inline]\nitem_fields:\n  x: '1'\n"
        self.assertIn("album_fields.y", self._refused(stored, stored + "album_fields:\n  y: '2'\n"))

    def test_refuses_plugin_command_options(self):
        stored = "plugins: [convert, chroma]\nconvert:\n  format: mp3\n"
        self.assertIn("convert.command", self._refused(stored, stored + "  command: x\n"))
        for plugin in ("badfiles", "keyfinder", "replaygain", "duplicates", "mbsubmit", "convert"):
            with self.subTest(plugin=plugin):
                self.assertIn(f"the {plugin} plugin",
                              self._refused(self.BASE, self.BASE.replace("[chroma]", f"[chroma, {plugin}]")))

    def test_refuses_locked_path_inside_a_new_editable_section(self):
        self.assertIn("import.log", self._refused(self.BASE, self.BASE + "import:\n  log: /tmp/x\n"))
        self.assertIn("fetchart.fallback", self._refused(self.BASE, self.BASE + "fetchart:\n  fallback: /tmp/x\n"))

    def test_refuses_import_set_fields_and_replace(self):
        # #461 F1/F2: set_fields can set `path`; `replace` holds the rules that
        # keep path templates inside `directory`.
        self.assertIn("import.set_fields",
                      self._refused(self.BASE, self.BASE + "import:\n  set_fields:\n    genre: Rock\n"))
        self.assertIn("replace", self._refused(self.BASE, self.BASE + "replace:\n  'x': y\n"))
        stored = self.BASE + "replace:\n  '^\\.': _\n"
        self.assertIn("replace", self._refused(stored, self.BASE))

    def test_path_templates_stay_editable(self):
        self.assertTrue(self._save(self.BASE, self.BASE + "paths:\n  default: $albumartist/$album/$title\n"
                                   "art_filename: folder\nimport:\n  move: yes\n")["ok"])

    def test_path_templates_are_locked_with_a_custom_replace_or_include(self):
        # #461 F2: only Beets' default `replace` rules are known to keep
        # templates inside `directory`.
        for stored in (self.BASE + "replace:\n  'x': y\n", self.BASE + "include: [more.yaml]\n"):
            with self.subTest(stored=stored):
                self.assertIn("paths.default", self._refused(stored, stored + "paths:\n  default: $album/$title\n"))
                self.assertIn("art_filename", self._refused(stored, stored + "art_filename: folder\n"))
                self.assertTrue(self._save(stored, stored + "va_name: VA\n")["ok"])

    def test_validation_refuses_aliases_non_text_keys_and_oversized_text(self):
        # #461 F3: decided on the node graph, before construction, in every mode.
        from backend.config_manager import validate_config_yaml
        cases = {
            "match: &m {}\nui: *m\n": "aliases",
            "match: &m {x: 1}\nui:\n  <<: *m\n": "aliases",
            "match:\n  1: x\n": "keys must be text",
            "a: " + "x" * (1024 * 1024) + "\n": "larger than 1 MiB",
            "a: " + "[" * 5000 + "]" * 5000 + "\n": "nested too deeply",
            "match: 2026-99-99\n": "could not be read",
        }
        for text, reason in cases.items():
            with self.subTest(reason=reason):
                ok, msg = validate_config_yaml(text)
                self.assertFalse(ok)
                self.assertIn(reason, msg)
        self.assertEqual(validate_config_yaml("match:\n  '1': x\n<<: {a: 1}\n"), (True, ""))
        with self.assertRaises(ConfigValidationError):
            self._save(self.BASE, self.BASE + "match: &m {}\nui: *m\n")
        self.assertEqual(self.path.read_text(encoding="utf-8"), self.BASE)

    def test_refuses_unparseable_or_non_mapping_text(self):
        from backend.config_manager import refuse_code_execution_edits
        for new in ("- just\n- a list\n", "a: [\n"):
            with self.subTest(new=new), self.assertRaises(ConfigCodeExecutionEditRefused):
                refuse_code_execution_edits(self.BASE, new)

    def test_allows_safe_edits_including_files_that_already_have_hooks(self):
        stored = self.BASE + "pluginpath: [/opt/p]\nhook:\n  hooks: []\n"
        self.assertTrue(self._save(stored, stored + "import:\n  copy: yes\n")["ok"])
        self.assertTrue(self._save(self.BASE, self.BASE.replace("[chroma]", "[chroma, fetchart]")
                                   + "match:\n  strong_rec_thresh: 0.1\nfetchart:\n  minwidth: 500\n")["ok"])
        # Removing a plugin is always allowed.
        self.assertTrue(self._save(self.BASE, "directory: /music\nplugins: []\n")["ok"])

    def test_revert_cannot_reintroduce_a_hook(self):
        from backend.config_manager import get_config_backup_path
        self.path.write_text(self.BASE, encoding="utf-8")
        # A backup left from the two-container layout may still hold a hook.
        get_config_backup_path(self.path).write_text(self.BASE + "hook:\n  hooks: []\n", encoding="utf-8")
        with self.assertRaises(ConfigCodeExecutionEditRefused):
            revert_config(expected_revision=compute_revision(self.BASE), config_path=self.path)
        self.assertEqual(self.path.read_text(encoding="utf-8"), self.BASE)

    def test_apply_recommended_plugins_is_guarded(self):
        # The opt-in edit goes through the same guard. It no longer offers a
        # refused plugin, so widen its list to prove the guard still fires.
        from backend import beets_plugins
        self.path.write_text(self.BASE, encoding="utf-8")
        with mock.patch.object(beets_plugins, "RECOMMENDED_CONFIG_PLUGINS", ["replaygain"]), \
                self.assertRaises(ConfigCodeExecutionEditRefused) as ctx:
            beets_plugins.apply_recommended_plugins(self.path, ["replaygain"])
        self.assertIn("replaygain", str(ctx.exception))
        self.assertEqual(self.path.read_text(encoding="utf-8"), self.BASE)

    def test_apply_recommended_plugins_adds_no_pluginpath(self):
        # WB-01 (c): it used to add `pluginpath:`, so the guard refused
        # every apply on a config without one.
        import yaml
        from backend.beets_plugins import apply_recommended_plugins
        self.path.write_text(self.BASE, encoding="utf-8")
        result = apply_recommended_plugins(self.path, ["fetchart"])
        self.assertEqual(result["added"], ["fetchart"])
        doc = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        self.assertNotIn("pluginpath", doc)
        self.assertIn("fetchart", doc["plugins"])

    def _route_save(self, stored, new):
        import json
        import app as app_module
        self.path.write_text(stored, encoding="utf-8")
        body = {"content": new, "expected_revision": compute_revision(stored)}
        with mock.patch("backend.config_manager.get_config_path", return_value=self.path), \
             app_module.app.test_request_context("/api/config", method="POST", data=json.dumps(body),
                                                 content_type="application/json"):
            result = app_module.save_config()
        resp, status = result if isinstance(result, tuple) else (result, result.status_code)
        return resp, status

    def test_route_disabled_plugins_edits_that_load_only_safe_plugins(self):
        # #892 review: the advice for `disabled_plugins` / `config_invalid`
        # must be something Settings › config.yaml can actually save.
        cases = (
            ("plugins: [musicbrainz]\ndisabled_plugins: [musicbrainz]\n",
             "plugins: [musicbrainz]\ndisabled_plugins: []\n", 200),
            ("plugins: [musicbrainz]\ndisabled_plugins: true\n",
             "plugins: [musicbrainz]\ndisabled_plugins: []\n", 200),
            ("plugins: [musicbrainz, fetchart]\n",
             "plugins: [musicbrainz, fetchart]\ndisabled_plugins: [fetchart]\n", 200),  # disable more
            ("plugins: [hook]\ndisabled_plugins: [hook]\n", "plugins: [hook]\ndisabled_plugins: []\n", 403),
            ("plugins: [convert, musicbrainz]\ndisabled_plugins: true\n",
             "plugins: [convert, musicbrainz]\ndisabled_plugins: []\n", 403),
            ("plugins: [musicbrainz]\ndisabled_plugins: []\n",
             "plugins: [musicbrainz]\ndisabled_plugins: true\n", 403),  # never write an invalid value
        )
        for stored, new, status in cases:
            with self.subTest(stored=stored, new=new):
                resp, got = self._route_save(stored, new)
                self.assertEqual(got, status, resp.get_json())
                self.assertEqual(self.path.read_text(encoding="utf-8"), new if status == 200 else stored)
                if status == 403:
                    self.assertEqual(resp.get_json()["code"], "CONFIG_CODE_EXECUTION_EDIT_REFUSED")

    def test_route_disabled_plugins_cannot_be_bypassed(self):
        # #892 security F1: an included file can list a plugin config.yaml does
        # not show, so a non-safe name never leaves disabled_plugins from the
        # web, and invalid -> list is refused when `include` is present.
        # F2: `[true]` and `[1]` compare equal in Python but not in Beets.
        cases = (
            ("include: [extra.yaml]\ndisabled_plugins: [hook]\n", "include: [extra.yaml]\ndisabled_plugins: []\n"),
            ("disabled_plugins: [hook, musicbrainz]\n", "disabled_plugins: [musicbrainz]\n"),
            ("include: [extra.yaml]\nplugins: [musicbrainz]\ndisabled_plugins: true\n",
             "include: [extra.yaml]\nplugins: [musicbrainz]\ndisabled_plugins: []\n"),
            ("plugins: [musicbrainz]\ndisabled_plugins: [true]\n", "plugins: [musicbrainz]\ndisabled_plugins: [1]\n"),
            ("plugins: [musicbrainz]\ndisabled_plugins: [1.0]\n", "plugins: [musicbrainz]\ndisabled_plugins: [1]\n"),
        )
        for stored, new in cases:
            with self.subTest(stored=stored, new=new):
                resp, status = self._route_save(stored, new)
                self.assertEqual(status, 403, resp.get_json())
                self.assertEqual(resp.get_json()["code"], "CONFIG_CODE_EXECUTION_EDIT_REFUSED")
                self.assertEqual(self.path.read_text(encoding="utf-8"), stored)

    def test_route_musicbrainz_enabled_no_can_be_removed(self):
        stored = "plugins: [web]\nmusicbrainz:\n  enabled: no\n"
        resp, status = self._route_save(stored, "plugins: [web, musicbrainz]\n")
        self.assertEqual(status, 200, resp.get_json())

    def test_route_returns_403_with_reason(self):
        import json
        import app as app_module
        stored = self.BASE
        self.path.write_text(stored, encoding="utf-8")
        body = {"content": stored + "pluginpath: [/tmp/evil]\n", "expected_revision": compute_revision(stored)}
        with mock.patch("backend.config_manager.get_config_path", return_value=self.path), \
             app_module.app.test_request_context("/api/config", method="POST", data=json.dumps(body),
                                                 content_type="application/json"):
            resp, status = app_module.save_config()
        self.assertEqual(status, 403)
        self.assertEqual(resp.get_json()["code"], "CONFIG_CODE_EXECUTION_EDIT_REFUSED")
        self.assertIn("pluginpath", resp.get_json()["error"])
        self.assertEqual(self.path.read_text(encoding="utf-8"), stored)


class TestChangedPathsIsBounded(unittest.TestCase):
    """#463 NB1: a maliciously aliased or deeply-nested *stored* config.yaml is
    loaded by refuse_code_execution_edits before any shape check (reachable only
    by a server-side file write). The diff walk must stay bounded, and the bound
    must not change the reported changed-paths / refuse decision for normal
    configs -- only pathological inputs are newly capped (fail closed)."""

    def test_normal_config_reports_the_same_changed_paths(self):
        # Regression: identical output to the unbounded walk for a realistic
        # before/after edit (no shared nodes, shallow nesting).
        from backend.config_manager import _changed_paths
        old = {"import": {"copy": True}, "match": {"strong_rec_thresh": 0.04}}
        new = {"import": {"copy": True, "move": True},
               "match": {"strong_rec_thresh": 0.1}, "va_name": "VA"}
        self.assertEqual(
            _changed_paths(old, new),
            [("import", "move"), ("match", "strong_rec_thresh"), ("va_name",)],
        )

    def test_aliased_doubling_structure_is_bounded_not_combinatorial(self):
        # safe_load turns aliased YAML into shared references; 30 doublings is
        # 2**30 logical references to one leaf. Without the id()-visited bound
        # this walk does not return in any reasonable time (issue: n=30 -> 17s
        # and climbing). With it, the first shared-node revisit raises the
        # bound signal immediately (fail closed).
        from backend.config_manager import _DiffWalkBounded, _changed_paths
        node = {"leaf": "v"}
        for _ in range(30):
            node = {"a": node, "b": node}  # both keys share the SAME child
        start = time.monotonic()
        with self.assertRaises(_DiffWalkBounded):
            _changed_paths(node, {})
        self.assertLess(time.monotonic() - start, 5.0)  # issue-requested timeout guard

    def test_deep_nesting_fails_closed_instead_of_recursing_unboundedly(self):
        # A linear chain far deeper than any real config. Without the depth cap
        # this raises RecursionError (CPython ~1000 frames); with it, it raises
        # the bound signal at the cap and never recurses into the 5100-deep tail.
        from backend.config_manager import _DiffWalkBounded, _changed_paths
        node = {"leaf": "v"}
        for _ in range(5000):
            node = {"k": node}
        with self.assertRaises(_DiffWalkBounded):
            _changed_paths(node, {})

    def test_refuse_guard_refuses_an_aliased_stored_config_quickly(self):
        # The real entry point: an aliased stored config.yaml (old_text, as a
        # server-side write could leave it) against a normal browser edit. The
        # guard must refuse (fail closed) fast, not hang in the diff walk.
        from backend.config_manager import refuse_code_execution_edits
        lines = ["l0: &l0 {leaf: v}"]
        for i in range(1, 31):
            lines.append(f"l{i}: &l{i} {{a: *l{i - 1}, b: *l{i - 1}}}")
        lines.append("top: *l30")
        aliased_old = "\n".join(lines) + "\n"
        start = time.monotonic()
        with self.assertRaises(ConfigCodeExecutionEditRefused):
            refuse_code_execution_edits(aliased_old, "directory: /music\n")
        self.assertLess(time.monotonic() - start, 5.0)

    def test_revisited_alias_cannot_hide_a_locked_descendant(self):
        # Fail-closed regression: a stored node shared (aliased) between a key
        # whose child is NOT locked (match.log) and one where it IS locked
        # (import.log). A dedup that classified the second occurrence by its own
        # path would allow removing the locked import.log; the bound must refuse.
        from backend.config_manager import refuse_code_execution_edits
        old = "match: &x {log: /tmp/log}\nimport: *x\n"
        with self.assertRaises(ConfigCodeExecutionEditRefused):
            refuse_code_execution_edits(old, "match: null\nimport: null\n")

    def test_aliased_and_recursive_lists_are_bounded_not_unbounded(self):
        # #463 NB1 F1 (QA): LIST leaves must be bounded too. Without the bound a
        # mutually-recursive aliased list raised an uncaught RecursionError and
        # an aliased doubling-list did exponential `==`; both now raise the
        # bound signal (-> refuse), fail closed. (Not reachable via the real
        # callers -- the NEW side is validated alias-free -- but the walk itself
        # is now self-bounded for crafted lists.)
        from backend.config_manager import _DiffWalkBounded, _changed_paths

        cyclic_a: list = []
        cyclic_a.append(cyclic_a)  # a = [a]
        cyclic_b: list = []
        cyclic_b.append(cyclic_b)
        with self.assertRaises(_DiffWalkBounded):
            _changed_paths({"x": cyclic_a}, {"x": cyclic_b})

        def doubling_list(n):
            node = ["leaf"]
            for _ in range(n):
                node = [node, node]  # both elements share the SAME child
            return node
        start = time.monotonic()
        with self.assertRaises(_DiffWalkBounded):
            _changed_paths({"x": doubling_list(30)}, {"x": doubling_list(30)})
        self.assertLess(time.monotonic() - start, 5.0)

    def test_normal_lists_report_the_same_changed_paths(self):
        # Regression: a list stays atomic (reports its own path, not per-index),
        # and equal lists report nothing -- identical to the unbounded `==`.
        from backend.config_manager import _changed_paths
        self.assertEqual(
            _changed_paths({"plugins": ["web", "chroma"]}, {"plugins": ["web", "fetchart"]}),
            [("plugins",)])
        self.assertEqual(_changed_paths({"plugins": ["web"]}, {"plugins": ["web"]}), [])
        # A list of mappings (valid YAML) compares structurally, still atomic.
        self.assertEqual(_changed_paths({"x": [{"a": 1}]}, {"x": [{"a": 1}]}), [])
        self.assertEqual(_changed_paths({"x": [{"a": 1}]}, {"x": [{"a": 2}]}), [("x",)])

    def test_locked_descendant_under_an_alias_is_still_refused_when_walkable(self):
        # When the locked key is reached before any revisit, it is refused by
        # the normal path (sanity check that the bound didn't over-broaden).
        from backend.config_manager import refuse_code_execution_edits
        old = "import: &x {log: /tmp/log}\nui: *x\n"
        with self.assertRaises(ConfigCodeExecutionEditRefused):
            refuse_code_execution_edits(old, "directory: /music\nplugins: [chroma]\n")


if __name__ == "__main__":
    unittest.main()
