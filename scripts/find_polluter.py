"""Run discover order; report the first test after which beets config paths contain canonical_artist."""
import os
import sys
import unittest

root = sys.argv[1]
sys.path[:0] = [os.path.join(root, "tests"), root]
os.chdir(root)
from beets import config  # noqa: E402


def polluted():
    try:
        return any("canonical_artist" in str(v.get()) for _k, v in config["paths"].items())
    except Exception:
        return False


class R(unittest.TextTestResult):
    def stopTest(self, test):
        super().stopTest(test)
        if polluted() and not getattr(R, "seen", False):
            R.seen = True
            print("\nPOLLUTER:", test.id(), flush=True)
            for s in config.sources:
                print("  source:", getattr(s, "filename", None), str(dict(s).get("paths", ""))[:300], flush=True)


suite = unittest.defaultTestLoader.discover(os.path.join(root, "tests"), pattern=sys.argv[2] if len(sys.argv) > 2 else "test_*.py")
print("polluted after import:", polluted(), flush=True)
unittest.TextTestRunner(resultclass=R, verbosity=0, stream=open(os.devnull, "w")).run(suite)
print("DONE", flush=True)
