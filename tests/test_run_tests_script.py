"""scripts/run_tests.py must never drop a test class when it splits a module."""
import contextlib
import io
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.append(str(ROOT / "scripts"))  # workers unpickle run_tests._run by name
import run_tests  # noqa: E402

MODULE = "_bwm_runtest_only_probe"
SOURCE = '''import unittest

class RunTestOnly(unittest.TestCase):
    def runTest(self):
        self.fail("must run")

class Normal(unittest.TestCase):
    def test_ok(self):
        pass
'''


class SplitModuleKeepsRunTestOnlyClassesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, True))
        Path(tmp, MODULE + ".py").write_text(SOURCE, encoding="utf-8")
        sys.path.insert(0, tmp)  # spawned workers inherit sys.path
        self.addCleanup(sys.path.remove, tmp)
        self.addCleanup(sys.modules.pop, MODULE, None)

    def test_classes_includes_a_runtest_only_class(self):
        self.assertEqual(run_tests._classes(MODULE), [f"{MODULE}.Normal", f"{MODULE}.RunTestOnly"])

    def test_failing_runtest_only_class_fails_the_run(self):
        # Unknown modules are estimated at 60 s, over --split-seconds, so this
        # module is split into classes: the failing runTest class must still run.
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = run_tests.main(["-j", "1", "--slowest", "0", MODULE])
        self.assertNotEqual(code, 0, out.getvalue())
        self.assertIn("Ran 2 tests", out.getvalue())
        self.assertIn(f"{MODULE}.RunTestOnly", out.getvalue())


HANG_MODULE = "_bwm_runtest_hang_probe"
HANG_SOURCE = '''import time, unittest

class Hang(unittest.TestCase):
    def test_hang(self):
        time.sleep(3600)  # wedge a worker, like the #466 Beets db-lock deadlock
'''


class StallWatchdogFailsInsteadOfHangingTests(unittest.TestCase):
    """#466: a wedged worker must fail the run within the stall timeout, not
    block to GitHub's 6h job ceiling. run_tests calls os._exit on a stall, so
    this runs it in a subprocess."""

    @unittest.skipUnless(sys.platform != "win32", "watchdog SIGABRT dump is POSIX-only")
    def test_a_hung_unit_trips_the_watchdog(self):
        import os
        import subprocess
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, True))
        Path(tmp, HANG_MODULE + ".py").write_text(HANG_SOURCE, encoding="utf-8")
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join([tmp, str(ROOT / "scripts"), env.get("PYTHONPATH", "")])
        env["RUN_TESTS_STALL_TIMEOUT"] = "20"  # > worker startup (imports app.py), < the 3600s hang
        proc = subprocess.run(
            [sys.executable, "-c",
             f"import sys, run_tests; sys.exit(run_tests.main(['-j','1','--slowest','0','{HANG_MODULE}']))"],
            env=env, capture_output=True, text=True, timeout=180,
        )
        self.assertEqual(proc.returncode, 1, (proc.stdout + proc.stderr)[-3000:])
        self.assertIn("wedged", proc.stderr)
        self.assertIn(HANG_MODULE, proc.stderr)


CRASH_MODULE = "_bwm_runtest_crash_probe"
CRASH_SOURCE = '''import os, unittest

class Crash(unittest.TestCase):
    def test_crash(self):
        os._exit(0)  # kill the worker mid-test -> BrokenProcessPool
'''
SLEEP_MODULE = "_bwm_runtest_sleep_probe"
SLEEP_SECONDS = 60
SLEEP_SOURCE = f'''import time, unittest

class Sleep(unittest.TestCase):
    def test_sleep(self):
        time.sleep({SLEEP_SECONDS})  # a healthy pool still mid-test when another dies
'''


class BrokenPoolDoesNotHangOnLiveWorkersTests(unittest.TestCase):
    """A dead worker must not make the run wait for the OTHER pools. With -j 2
    one unit crashes its worker (BrokenProcessPool) while the other is mid-test;
    the run must fail fast, not join the live pool's shutdown(wait=True) for the
    whole remaining test duration. run_tests hard-exits (os._exit) on this path,
    so this runs it in a subprocess."""

    @unittest.skipUnless(sys.platform != "win32", "subprocess + os._exit with live spawn workers is POSIX/CI-validated")
    def test_dead_worker_exits_without_waiting_for_the_live_pool(self):
        import os
        import subprocess
        import time
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, True))
        Path(tmp, CRASH_MODULE + ".py").write_text(CRASH_SOURCE, encoding="utf-8")
        Path(tmp, SLEEP_MODULE + ".py").write_text(SLEEP_SOURCE, encoding="utf-8")
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join([tmp, str(ROOT / "scripts"), env.get("PYTHONPATH", "")])
        started = time.monotonic()
        proc = subprocess.run(
            [sys.executable, "-c",
             "import sys, run_tests; sys.exit(run_tests.main("
             f"['-j','2','--slowest','0','{CRASH_MODULE}','{SLEEP_MODULE}']))"],
            env=env, capture_output=True, text=True, timeout=SLEEP_SECONDS + 120,
        )
        elapsed = time.monotonic() - started
        tail = (proc.stdout + proc.stderr)[-3000:]
        self.assertEqual(proc.returncode, 1, tail)
        self.assertIn("A worker process died", proc.stderr)
        # The fix: exit on the dead worker instead of joining the live pool's
        # shutdown(wait=True). Without it the run blocks ~SLEEP_SECONDS. Generous
        # margin over worker startup (each pool imports app.py) keeps CI stable.
        self.assertLess(elapsed, SLEEP_SECONDS - 10,
                        f"run waited {elapsed:.1f}s for the live pool (sleeper={SLEEP_SECONDS}s)\n{tail}")


class DeterministicWorkerAssignmentTests(unittest.TestCase):
    """Worker assignment must be a stable function of the input, not of
    completion timing: the same units always land in the same worker, in the
    same order, so a state leak between units is reproducible, never a
    run-to-run flake (qa394 symlink edges). These drive run_tests._assign --
    the exact function main() uses to deal units to pools -- so the guarantee
    cannot silently drift from the implementation."""

    def test_round_robin_is_stable_and_balanced(self):
        # Distinct durations so the longest-first sort is exercised, not just
        # the round-robin deal: m09 is slowest, m00 fastest.
        units = {f"m{n:02d}": float(n) for n in range(10)}
        first = run_tests._assign(units, 4)
        self.assertEqual(first, run_tests._assign(units, 4))  # pure function of the input
        self.assertEqual(sorted(u for b in first for u in b), sorted(units))  # nothing dropped
        self.assertLessEqual(max(len(b) for b in first) - min(len(b) for b in first), 1)  # balanced
        # Longest-first order (m09, m08, ...) dealt round-robin puts the slowest
        # units in pool 0: units at indices 0, 4, 8 of the sorted order.
        self.assertEqual(first[0], ["m09", "m05", "m01"])

    def test_duration_sort_breaks_ties_by_name(self):
        # Equal durations -> stable order falls back to name, reversed; one pool
        # gets the whole sorted order.
        self.assertEqual(run_tests._assign({"b": 60.0, "a": 60.0, "c": 60.0}, 1), [["c", "b", "a"]])


class SuiteEnvSurvivesTests(unittest.TestCase):
    def test_no_test_module_calls_patch_stopall(self):
        # stopall also stops the suite-wide env patcher test_ai_batch_retry_race
        # starts at import, so later tests in the same process lose that env.
        offenders = [p.name for p in (ROOT / "tests").glob("test_*.py")
                     if re.search(r"patch\.stopall\s*[(),]", p.read_text(encoding="utf-8"))]
        self.assertEqual(offenders, [], "stop your own patchers instead of mock.patch.stopall")


if __name__ == "__main__":
    unittest.main()
