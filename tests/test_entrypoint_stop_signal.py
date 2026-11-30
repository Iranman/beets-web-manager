"""#294: the container entrypoint runs briefly as PID 1 bash before it execs
tini. As PID 1 with no trap, bash ignores SIGTERM, and even with a trap set a
signal is not handled until the current *foreground* command returns -- so a
`docker stop` arriving during the root `chown -R` walk (a /config of ~400k
files takes seconds) waited the full stop timeout and was SIGKILLed (exit 137)
instead of stopping promptly (exit 143).

The fix: trap TERM/INT during the root phase and run each recursive chown as a
backgrounded child with `& wait`, so the signal is handled mid-walk -- kill the
child and exit 128+signal (143 TERM / 130 INT).

Static checks bind the fix to the real entrypoint; the behavioral checks prove
the trap + background + wait mechanism actually yields a prompt 143/130
mid-walk (and that the old foreground pattern does not). The behavioral checks
need a POSIX bash with real signal delivery, so they run on Linux/CI only
(TEST-ENV-001), not on the Windows dev host.
"""
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENTRYPOINT = ROOT / "docker" / "web-manager-entrypoint.sh"
SRC = ENTRYPOINT.read_text(encoding="utf-8")

# The fixed pattern, standalone: a trap that kills the backgrounded child and
# exits 128+signal, with the "walk" replaced by a sleep so the test is fast.
FIXED = r"""
chown_child=""
on_root_signal() { [ -n "$chown_child" ] && kill -TERM "$chown_child" 2>/dev/null; exit "$1"; }
trap 'on_root_signal 143' TERM
trap 'on_root_signal 130' INT
( sleep "$2"; kill -"$1" $$ ) &
sleep 30 & chown_child=$!      # stands in for `chown -R` over a huge tree
wait "$chown_child" || true
chown_child=""
echo PROCEEDED
"""

# The old (buggy) pattern: trap set, but the walk runs in the FOREGROUND, so the
# signal is deferred until it returns.
BUGGY = r"""
trap 'exit 143' TERM
( sleep "$2"; kill -TERM $$ ) &
sleep 30                       # foreground walk: trap deferred until it returns
echo PROCEEDED
"""


def _run(script, sig, delay, timeout):
    with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as fh:
        fh.write(script)
        path = fh.name
    t0 = time.monotonic()
    proc = subprocess.run(["bash", path, sig, str(delay)], capture_output=True,
                          text=True, timeout=timeout)
    return proc, time.monotonic() - t0


class EntrypointSourceTests(unittest.TestCase):
    """Static: the real entrypoint wires the fix in."""

    def test_term_and_int_are_trapped(self):
        self.assertRegex(SRC, r"trap\s+'[^']*143[^']*'\s+TERM")
        self.assertRegex(SRC, r"trap\s+'[^']*130[^']*'\s+INT")

    def test_recursive_chown_is_backgrounded_and_waited(self):
        # The slow walks must run as `chown -R ... &` so the trap can fire
        # mid-walk, then be waited on.
        self.assertRegex(SRC, r"chown -R \"\$RUN_AS\" \"\$1\"[^\n]*&")
        self.assertRegex(SRC, r'wait "\$chown_child"')

    def test_trap_is_released_before_the_exec_handoff(self):
        # tini owns signals once exec'd; the root-phase trap must not linger.
        self.assertRegex(SRC, r"trap - TERM INT\s*\nexec gosu")


@unittest.skipUnless(sys.platform != "win32" and shutil.which("bash"),
                     "needs POSIX bash with real signal delivery (Linux/CI)")
class EntrypointSignalBehaviorTests(unittest.TestCase):
    """Behavioral: the fixed pattern stops promptly mid-walk; the old one does
    not."""

    def test_sigterm_mid_walk_exits_143_promptly(self):
        proc, elapsed = _run(FIXED, "TERM", 0.3, timeout=10)
        self.assertEqual(proc.returncode, 143, proc.stderr)
        self.assertNotIn("PROCEEDED", proc.stdout)
        self.assertLess(elapsed, 5, "stop was not prompt")

    def test_sigint_mid_walk_exits_130_promptly(self):
        proc, elapsed = _run(FIXED, "INT", 0.3, timeout=10)
        self.assertEqual(proc.returncode, 130, proc.stderr)
        self.assertNotIn("PROCEEDED", proc.stdout)
        self.assertLess(elapsed, 5, "stop was not prompt")

    def test_old_foreground_pattern_defers_the_signal(self):
        # Guards the regression: a foreground walk makes bash wait out the
        # whole walk (here it never finishes within the window), proving the
        # backgrounding is what makes the fix work.
        with self.assertRaises(subprocess.TimeoutExpired):
            _run(BUGGY, "TERM", 0.3, timeout=3)


if __name__ == "__main__":
    unittest.main()
