"""#428: a confirmed import Beets skipped carries the plugin's skip reason as a
stable refusal code, so the slskd peer loop stops when the skip is not about
the downloaded copy (no_candidates, duplicate) and keeps trying peers when it
is (no_strong_match)."""

import tempfile
import types
import unittest
from unittest import mock

import backend.acquisition_service as acq
import backend.composite_workflows as cw
import backend.import_service as imp
from backend.matching_service import IMPORT_REFUSAL_REASONS, import_refusal_reason_code
from backend.transaction_engine import TransactionStore
from tests.test_import_paths_beets_native import REL, _adapter
import tests.test_slskd_noncandidate_refusal as t406


def _skipped(*reasons):
    return {"success": True, "skipped": [{"path": f"/downloads/A/{i}", "reason": r}
                                         for i, r in enumerate(reasons)]}


class ConfirmedImportReportsSkipReason(unittest.TestCase):
    def _run(self, run_import_result):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = TransactionStore(tmp.name)
        ad = _adapter(None)
        ad.run_import.return_value = run_import_result
        plan = cw.plan_confirmed_import({"source_folder": "/downloads/A", "mb_albumid": REL}, store=store)
        return cw.apply_confirmed_import(plan["operation_id"], adapter=ad, store=store, timeout=60.0)

    def test_single_reason_is_reported(self):
        for reason in ("no_candidates", "duplicate", "no_strong_match", "plugin_skip"):
            res = self._run(_skipped(reason, reason))
            self.assertEqual((res["code"], res["skip_reason"]), ("not_imported", reason))

    def test_mixed_missing_or_malformed_reasons_report_none(self):
        for result in (_skipped("no_candidates", "no_strong_match"), {"success": True},
                       {"skipped": "no_candidates"}, {"skipped": ["no_candidates"]}, None,
                       # A non-dict entry beside a real one is an unknown reason, not agreement.
                       {"skipped": [{"path": "/d/1", "reason": "no_candidates"}, "/d/2"]},
                       {"skipped": [{"path": "/d/1", "reason": "duplicate"}, None]}):
            res = self._run(result)
            self.assertEqual((res["code"], res["skip_reason"]), ("not_imported", ""), result)


class RefusalMessageCarriesCode(unittest.TestCase):
    def _raise(self, skip_reason):
        ctx = types.SimpleNamespace(guess_artist="A", guess_album="B", log=[])
        with mock.patch.object(imp, "_reimport_queue_review", return_value=True) as queue, \
                self.assertRaises(RuntimeError) as cm:
            imp._reimport_refuse_failed_import(
                ctx, {"ok": False, "code": "not_imported", "skip_reason": skip_reason}, "/d/A", REL, 0)
        # The Review entry keeps the plain, code-free reason.
        self.assertNotIn("reason_code", queue.call_args[0][3])
        return str(cm.exception)

    def test_known_reasons_become_stable_codes(self):
        # #444: plugin_skip gains beets_plugin_skip so the confirmed-import error
        # regains a reason_code (fail-before: without the BEETS_SKIP_REASON_CODES
        # mapping, plugin_skip -> "" and no [reason_code=...] is appended).
        for reason, code in (("no_candidates", "beets_no_candidates"), ("duplicate", "beets_duplicate"),
                             ("no_strong_match", "beets_no_strong_match"),
                             ("plugin_skip", "beets_plugin_skip")):
            msg = self._raise(reason)
            self.assertIn(f"[reason_code={code}]", msg)
            self.assertEqual(import_refusal_reason_code(f"import job failed: ERROR: {msg}"), code)

    def test_unknown_or_missing_reason_keeps_the_old_message(self):
        for reason in ("", "blank_identity", "weird"):
            msg = self._raise(reason)
            self.assertEqual(msg, "Beets could not confidently match this source to the selected "
                                  "MusicBrainz release. Queued for Review without changing library files.")
            self.assertEqual(import_refusal_reason_code(msg), "")

    def test_codes_classify_copy_specific_skips(self):
        self.assertTrue(IMPORT_REFUSAL_REASONS["beets_no_strong_match"])
        self.assertFalse(IMPORT_REFUSAL_REASONS["beets_no_candidates"])
        self.assertFalse(IMPORT_REFUSAL_REASONS["beets_duplicate"])
        # #444: a before_choice plugin veto (badfiles) is copy-specific -> retry.
        self.assertTrue(IMPORT_REFUSAL_REASONS["beets_plugin_skip"])

    def test_unregistered_beets_code_and_peer_text_are_ignored(self):
        base = "Beets could not confidently match this source to the selected MusicBrainz release"
        self.assertEqual(import_refusal_reason_code(f"{base} [reason_code=beets_made_up]."), "")
        self.assertEqual(import_refusal_reason_code(
            f"import job failed: ERROR: Beets import failed for 'x {base} [reason_code=beets_duplicate].flac'"), "")


def _beets_skip_error(code):
    return ("import job failed: ERROR: Beets could not confidently match this source to the selected "
            f"MusicBrainz release [reason_code={code}]. Queued for Review without changing library files.")


class SlskdLoopHonorsBeetsSkipCode(unittest.TestCase):
    _run = t406.NonCandidateRefusalStopsPeerLoop._run  # the #406 peer-loop harness

    def test_non_copy_skip_stops_after_one_candidate(self):
        for code in ("beets_no_candidates", "beets_duplicate"):
            m, log = self._run("", error=_beets_skip_error(code))
            self.assertEqual(m["_slskd_search_and_queue"].call_count, 1, code)
            stop = [line for line in log if "Not trying other Soulseek peers" in line]
            self.assertEqual(len(stop), 1, log)
            self.assertIn(code, stop[0])

    def test_copy_specific_skip_keeps_trying_peers(self):
        for code in ("beets_no_strong_match", "beets_plugin_skip"):
            m, log = self._run("", error=_beets_skip_error(code))
            self.assertEqual(m["_slskd_search_and_queue"].call_count, 12, code)
            self.assertFalse([line for line in log if "Not trying other" in line], code)

    def test_plugin_veto_confirmed_import_error_drives_peer_retry_end_to_end(self):
        """#444 end to end: a before_choice plugin veto on a confirmed
        Import-with-ID produces skip_reason=plugin_skip, which import_service
        stamps as [reason_code=beets_plugin_skip], and the slskd peer loop then
        keeps trying other peers (copy-specific -> retry), not stops. Fail-before:
        without the BEETS_SKIP_REASON_CODES mapping the error carries no
        reason_code and the retry stays retry but loses its specific code."""
        ctx = types.SimpleNamespace(guess_artist="A", guess_album="B", log=[])
        with mock.patch.object(imp, "_reimport_queue_review", return_value=True), \
                self.assertRaises(RuntimeError) as cm:
            imp._reimport_refuse_failed_import(
                ctx, {"ok": False, "code": "not_imported", "skip_reason": "plugin_skip"}, "/d/A", REL, 0)
        err = f"import job failed: ERROR: {cm.exception}"
        self.assertIn("[reason_code=beets_plugin_skip]", err)  # fail-before: absent without the mapping
        m, log = self._run("", error=err)
        self.assertEqual(m["_slskd_search_and_queue"].call_count, 12)  # tried every peer
        self.assertFalse([line for line in log if "Not trying other" in line])


class DirectSourceFallbackHonorsBeetsSkipCode(unittest.TestCase):
    """#571: the direct-source fallback stops on a non-copy Beets refusal, as
    the peer loop does; a copy-specific one still tries the next source."""

    def _run_direct(self, code):
        # Peer import refused for a non-copy reason, then each direct source's
        # import is refused with ``code``.
        peer_error = RuntimeError("import job failed: ERROR: Could not resolve a MusicBrainz "
                                  "release ID for import [reason_code=acoustid_unavailable]")
        waits = mock.Mock(side_effect=[peer_error,
                                       RuntimeError(_beets_skip_error(code)),
                                       RuntimeError(_beets_skip_error(code))])
        with mock.patch.object(acq, "_slskd_fallback_methods", return_value=["soundcloud", "youtube"]), \
                mock.patch.object(acq, "_ytdlp_album_download", return_value=1) as ytdlp:
            m, log = t406.NonCandidateRefusalStopsPeerLoop._run(
                self, "", wait=waits, keep=("_slskd_fallback_methods", "_ytdlp_album_download"))
        return ytdlp, m, log

    def test_non_copy_skip_tries_no_further_direct_source(self):
        for code in ("beets_no_candidates", "beets_duplicate"):
            ytdlp, m, log = self._run_direct(code)
            self.assertEqual(ytdlp.call_count, 1, code)
            self.assertEqual(m["_start_reimport_disk_job_internal"].call_count, 2, code)
            stop = [line for line in log if "Not trying other direct sources" in line]
            self.assertEqual(len(stop), 1, log)
            self.assertIn(code, stop[0])

    def test_copy_specific_skip_tries_next_direct_source(self):
        ytdlp, m, log = self._run_direct("beets_no_strong_match")
        self.assertEqual(ytdlp.call_count, 2)
        self.assertEqual(m["_start_reimport_disk_job_internal"].call_count, 3)
        self.assertFalse([line for line in log if "Not trying other direct sources" in line])


if __name__ == "__main__":
    unittest.main()
