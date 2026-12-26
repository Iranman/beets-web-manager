"""#961: on the slskd path, a recovery (carrier) job whose requested-track file
was kept unverified ends staged_for_slot_gate, without a direct-source refetch
and without an inline import. Reuses QA's slskd harness with a payload that
names the missing track, which is what mints a carrier."""
import tempfile
import unittest
from unittest import mock

import tests.test_qa961_slskd_review_then_fill as qa
import tests.test_requested_track_review_no_carrier as nc
from tests.test_requested_track_review_retained import WANTED


def setUpModule():
    qa.setUpModule()


class SlskdCarrierStaysStaged(qa.SlskdNoCarrierReview):
    def _carrier_run(self, *, fallback):
        state = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(state.cleanup)
        payload = dict(nc.NoCarrierGetEndsInReview.PAYLOAD,
                       missing_tracks=[{"track": 2, "title": "The Big Blue", "recording_id": WANTED}])
        with mock.patch.dict("os.environ", {"RECOVERY_CARRIER_STATE_DIR": state.name}), \
                mock.patch.object(nc.NoCarrierGetEndsInReview, "PAYLOAD", payload):
            return self._run(fallback=fallback, direct_ok=False)

    def test_carrier_no_fallback_ends_staged(self):
        result, rows, direct, _log = self._carrier_run(fallback=False)
        self.assertIsInstance(result, dict, result)
        self.assertEqual(result.get("reason_code"), "staged_for_slot_gate", result)
        self.assertEqual(direct, [])

    def test_carrier_fallback_ends_staged_without_refetch(self):
        result, rows, direct, _log = self._carrier_run(fallback=True)
        self.assertIsInstance(result, dict, result)
        self.assertEqual(result.get("reason_code"), "staged_for_slot_gate", result)
        self.assertEqual(direct, [], "no second copy is fetched while the first waits for its decision")

    # The inherited no-carrier tests already run in their own module.
    test_no_fallback = None
    test_fallback_direct_fails = None


if __name__ == "__main__":
    unittest.main()
