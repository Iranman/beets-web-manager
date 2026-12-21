"""The frontend's REASON map matches backend/acquisition_batch.py (#889 round 11).

Every code in ACQUISITION_REASON_CODES needs a frontend sentence with the
backend's exact words; every non-legacy frontend code must be one the backend
emits. Codes older builds wrote into persisted batches live in LEGACY_REASON.
"""
import json
import re
import unittest
from pathlib import Path

from backend.acquisition_batch import ACQUISITION_REASON_CODES, REASON_SENTENCES

CARD = Path(__file__).resolve().parents[1] / "frontend/src/features/acquisition/DownloadBatchCard.tsx"
ENTRY = re.compile(r'^\s*([a-z_]+):\s*("(?:[^"\\]|\\.)*"|[A-Za-z_.]+),\s*$')


def _block(source: str, name: str) -> dict:
    start = source.index(f"const {name}: Record<string, string> = {{")
    body = source[start:source.index("\n};", start)].splitlines()[1:]
    out = {}
    for line in body:
        if not line.strip() or line.strip().startswith("//"):
            continue
        m = ENTRY.match(line)
        assert m, f"{name}: one entry per line, got {line!r}"
        out[m.group(1)] = json.loads(m.group(2)) if m.group(2).startswith('"') else m.group(2)
    return out


class FrontendReasonCodes(unittest.TestCase):
    def setUp(self):
        source = CARD.read_text(encoding="utf-8")
        self.reason = _block(source, "REASON")
        self.legacy = _block(source, "LEGACY_REASON")

    def test_every_backend_code_has_the_backend_sentence(self):
        missing = [c for c in ACQUISITION_REASON_CODES if c not in self.reason]
        self.assertEqual(missing, [], "backend reason codes with no frontend sentence")
        for code in ACQUISITION_REASON_CODES:
            self.assertEqual(self.reason[code], REASON_SENTENCES[code], code)

    def test_no_frontend_code_the_backend_does_not_emit(self):
        extra = sorted(set(self.reason) - set(ACQUISITION_REASON_CODES))
        self.assertEqual(extra, [], "move codes the backend no longer emits to LEGACY_REASON")

    def test_legacy_codes_are_not_live_codes_and_reuse_live_sentences(self):
        self.assertEqual(sorted(set(self.legacy) & set(ACQUISITION_REASON_CODES)), [])
        for code, value in self.legacy.items():
            self.assertRegex(value, r"^REASON\.[a-z_]+$", code)
            self.assertIn(value.split(".", 1)[1], ACQUISITION_REASON_CODES, code)


if __name__ == "__main__":
    unittest.main()
