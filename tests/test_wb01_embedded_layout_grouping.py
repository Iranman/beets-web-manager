"""#894 item 3: proof, with real embedded Beets (no mocks), that a layout the
INVARIANT D rule calls a plain multi-disc album (``CD 01 [FLAC]`` +
``CD 02 [FLAC]``) is imported by Beets as ONE album with its disc numbers
and every track. A control layout (lettered sides) shows the driver tells a
merge from a split. Each layout runs in a fresh interpreter; sockets are
blocked."""

import json
import os
import site
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DRIVER = ROOT / "tests" / "fixtures" / "embedded_layout" / "driver.py"


def _beets_available() -> bool:
    try:
        import beets  # noqa: F401
        import mutagen  # noqa: F401
    except ImportError:
        return False
    return True


@unittest.skipUnless(_beets_available(), "needs beets==2.14.1 (requirements.txt)")
class EmbeddedLayoutGroupingTests(unittest.TestCase):
    def run_layout(self, layout: str) -> dict:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("BEETS_", "BEETSDIR"))}
        env.update({"BWM_ROOT": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTHONUSERBASE": os.environ.get("PYTHONUSERBASE") or site.getuserbase()})
        proc = subprocess.run([sys.executable, str(DRIVER), layout], cwd=str(ROOT), env=env,
                              capture_output=True, text=True, timeout=600)
        self.assertEqual(proc.returncode, 0, proc.stderr[-4000:])
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def test_format_suffix_discs_import_as_one_album(self):
        from backend.matching.edition_layout import classify_layout
        layout = classify_layout(0, {"CD 01 [FLAC]": 2, "CD 02 [FLAC]": 2})
        self.assertEqual((layout["action"], layout["conflict"]), ("unit", ""))
        out = self.run_layout("format_suffix_discs")
        self.assertEqual(len(out["imported_album_ids"]), 1, out)
        self.assertEqual(out["albums"], [{"album": "Layout Album", "items": [
            [1, 1, "One"], [1, 2, "Two"], [2, 1, "Three"], [2, 2, "Four"]]}])

    def test_plain_discs_import_as_one_album(self):
        out = self.run_layout("plain_discs")
        self.assertEqual(len(out["albums"]), 1, out)
        self.assertEqual(len(out["albums"][0]["items"]), 3)

    def test_control_lettered_sides_are_split(self):
        out = self.run_layout("sides_control")
        self.assertEqual(len(out["albums"]), 2, out)


if __name__ == "__main__":
    unittest.main()
