"""WB-01 T1.2: the slskd acquisition path reports real, structured transfer
state and bounds stalls, late completions, partial files, duplicates,
cancellation and rate limiting. slskd is faked; no network, no credentials."""

import io
import json
import tempfile
import unittest
from backend.slskd import cleanup_failed_candidate_files
import urllib.error
from pathlib import Path
from unittest import mock

from tests._module_time import module_time

import backend.app_runtime as rt
import backend.slskd_service as slskd
from backend.slskd import QueuedRemote

REMOTE = "Music\\Album\\01 - One.flac"
SIZE = 1000


class _Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def time(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


class _Event:
    """A job cancel event on the fake clock; set during the ``cancel_on``-th wait."""

    def __init__(self, clock, cancel_on=0):
        self.clock, self.cancel_on, self.waits, self._set = clock, cancel_on, 0, False

    def wait(self, seconds):
        self.waits += 1
        self.clock.t += seconds
        if self.cancel_on and self.waits >= self.cancel_on:
            self._set = True
        return self._set

    def is_set(self):
        return self._set


def _rec(state, transferred=0, size=SIZE, name=REMOTE, **extra):
    return {"id": "t1", "filename": name, "state": state, "size": size,
            "bytesTransferred": transferred, "bytesRemaining": size - transferred,
            "percentComplete": 100 * transferred // size, **extra}


def _listing(*recs):
    return [{"username": "peer", "directories": [{"directory": "Music\\Album", "files": list(recs)}]}]


class _WaitCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.clock = _Clock()
        self.states = []
        for patcher in (
            mock.patch.object(rt, "DOWNLOADS_ALLOWED_ROOTS", (self.root,)),
            mock.patch.object(rt, "TORRENT_SOURCE_ROOTS", ()),
            mock.patch.object(slskd, "DOWNLOADS_ROOT", self.root),
            module_time(slskd, time=self.clock.time, sleep=self.clock.sleep, monotonic=self.clock.time),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.remote = QueuedRemote(REMOTE, SIZE, self.clock.t)

    def _wait(self, polls, *, timeout=600, event=None, log=None):
        """``polls``: a function of the poll number (1-based) returning the
        listing, or raising."""
        calls = []

        def fake_req(method, path, body=None):
            calls.append((method, path))
            return polls(len(calls))

        self.log = [] if log is None else log
        with mock.patch.object(slskd, "_slskd_req", side_effect=fake_req):
            return slskd._slskd_wait_downloads(
                "peer", [self.remote], self.log, timeout=timeout,
                cancel_event=event or _Event(self.clock), on_state=self.states.append)

    def _files(self, summary):
        return {f["file"]: f for f in summary["files"]}


class StalledPeerTests(_WaitCase):
    def test_a_stalled_transfer_fails_with_its_last_real_progress_time(self):
        with self.assertRaisesRegex(RuntimeError, "Download stalled"):
            self._wait(lambda n: _listing(_rec("InProgress", 200, averageSpeed=50.0)))
        # The first poll moved bytes (0 -> 200); nothing moved after it.
        first_progress = self.states[0]["files"][0]["last_progress_at"]
        self.assertIsNotNone(first_progress)
        stalled = [s for s in self.states if s["files"][0]["state"] == "stalled"]
        self.assertTrue(stalled, [s["files"][0]["state"] for s in self.states])
        self.assertEqual(stalled[-1]["files"][0]["last_progress_at"], first_progress)
        self.assertIsNone(stalled[-1]["files"][0]["speed_bps"])  # no live transfer, no speed
        self.assertEqual(self.states[-1]["state"], "failed")
        self.assertIn("Download stalled", self.states[-1]["reason"])
        # Bounded: the stall window (180 s for a 600 s timeout), not the timeout.
        self.assertLess(self.clock.t - 1_000_000.0, 300)

    def test_peer_queue_wait_reports_the_queue_position(self):
        with self.assertRaisesRegex(RuntimeError, r"upload queue, position 7"):
            self._wait(lambda n: _listing(_rec("Queued, Remotely", placeInQueue=7)))
        f = self.states[0]["files"][0]
        self.assertEqual((f["state"], f["queue_position"]), ("queued_at_peer", 7))
        self.assertEqual(self.states[0]["state"], "queued_at_peer")


class LateCompletionTests(_WaitCase):
    def test_a_file_completing_after_the_timeout_is_used_not_discarded(self):
        # Progress each poll (no stall), still running at the deadline; slskd
        # reports it complete on the read made after the wait ran out.
        def polls(n):
            if n <= 3:
                return _listing(_rec("InProgress", 100 * n, averageSpeed=10.0))
            return _listing(_rec("Completed, Succeeded", SIZE))
        aldir, snapshots = self._wait(polls, timeout=30)
        self.assertTrue(snapshots)
        self.assertEqual(self.states[-1]["state"], "completed")
        self.assertTrue(any("completed after the wait ran out" in line for line in self.log), self.log)

    def _timed(self, done_after):
        """Real-time shaped: slskd's answer depends on the clock, not on
        how many reads were made. Bytes move ~100 KB per poll (no stall)."""
        start, big = self.clock.t, 50_000_000

        def polls(n):
            elapsed = self.clock.t - start
            if elapsed >= done_after:
                return _listing(_rec("Completed, Succeeded", big, size=big))
            return _listing(_rec("InProgress", int(elapsed * 10_000), size=big, averageSpeed=10_000.0))
        return polls

    def test_completion_inside_the_grace_after_the_600s_wait_is_used(self):
        # The wait runs out at 600 s; the file finishes at 605 s. The grace
        # (30 s for a 600 s wait) lets the late read see it.
        self._wait(self._timed(605), timeout=600)
        self.assertEqual(self.states[-1]["state"], "completed")
        self.assertTrue(any("completed after the wait ran out" in line for line in self.log), self.log)
        self.assertLessEqual(self.clock.t - 1_000_000.0, 600 + 10 + 30)  # bounded

    def test_completion_after_the_grace_is_still_a_timeout(self):
        with self.assertRaisesRegex(RuntimeError, "Download timeout"):
            self._wait(self._timed(700), timeout=600)

    def test_cancel_during_the_grace_returns_at_once_without_another_read(self):
        clock = self.clock

        class _CancelInGrace(_Event):
            def wait(self, seconds):
                if seconds != 10:  # the grace wait, not a poll interval
                    self._set = True
                    return True    # set: returns at once, the clock does not move
                return super().wait(seconds)

        reads = []
        polls = self._timed(10_000)
        with self.assertRaisesRegex(RuntimeError, "^cancelled$"):
            self._wait(lambda n: (reads.append(n), polls(n))[1], timeout=600,
                       event=_CancelInGrace(clock))
        self.assertEqual(len(reads), 60)  # the 60 in-wait polls; no late read
        self.assertEqual(self.states[-1]["reason"], "cancelled")

    def test_still_running_after_the_late_read_is_a_timeout(self):
        with self.assertRaisesRegex(RuntimeError, "Download timeout"):
            self._wait(lambda n: _listing(_rec("InProgress", 100 * n, averageSpeed=10.0)), timeout=30)


class CancelMidTransferTests(_WaitCase):
    def test_cancel_during_a_transfer_ends_at_once_and_says_so(self):
        event = _Event(self.clock, cancel_on=2)
        with self.assertRaisesRegex(RuntimeError, "^cancelled$"):
            self._wait(lambda n: _listing(_rec("InProgress", 300, averageSpeed=10.0)), event=event)
        self.assertEqual(event.waits, 2)
        self.assertEqual((self.states[-1]["state"], self.states[-1]["reason"]), ("failed", "cancelled"))
        # The partial transfer's progress is kept in the final state.
        self.assertEqual(self.states[-1]["files"][0]["bytes_transferred"], 300)


class PartialFileTests(_WaitCase):
    def test_a_partial_file_with_the_queued_name_is_not_a_finished_download(self):
        partial = self.root / "Album" / "01 - One.flac"
        partial.parent.mkdir(parents=True)
        partial.write_bytes(b"x" * 10)  # slskd still writing it
        with self.assertRaisesRegex(RuntimeError, "Download timeout"):
            self._wait(lambda n: _listing(_rec("InProgress", 10 * n)), timeout=30)
        self.assertTrue(partial.exists())  # never removed by the wait

    def test_a_full_size_file_on_disk_counts_as_downloaded(self):
        full = self.root / "Album" / "01 - One.flac"
        full.parent.mkdir(parents=True)
        full.write_bytes(b"x" * SIZE)
        self._wait(lambda n: _listing(_rec("InProgress", 10)), timeout=30)
        self.assertEqual(self.states[-1]["state"], "completed")


class FailedAtPeerTests(_WaitCase):
    def test_every_file_errored_at_the_peer_fails_at_once_with_the_reason(self):
        with self.assertRaisesRegex(RuntimeError, "SLSKD rejected 1/1.*Transfer error"):
            self._wait(lambda n: _listing(_rec("Completed, Errored", 0, exception="Transfer error")))
        self.assertEqual(self.clock.t - 1_000_000.0, 10)  # one poll, no stall wait
        f = self.states[-1]["files"][0]
        self.assertEqual((f["state"], f["reason"]), ("failed", "Transfer error"))

    def test_a_failure_text_with_no_exception_is_redacted_everywhere(self):
        """#889 review: an empty exception fell back to slskd's raw
        stateDescription in the raised error (child and batch state)."""
        rec = _rec("Completed, Rejected", 0, exception="", stateDescription="Rejected: api_key=hunter2")
        with self.assertRaises(RuntimeError) as raised:
            self._wait(lambda n: _listing(rec))
        self.assertIn("SLSKD rejected 1/1", str(raised.exception))
        self.assertNotIn("hunter2", str(raised.exception))
        self.assertNotIn("hunter2", json.dumps(self.states))
        self.assertNotIn("hunter2", " ".join(self.log))

    def test_an_old_cancelled_record_does_not_hide_the_live_one(self):
        old = _rec("Completed, Cancelled", 0)
        live = _rec("Completed, Succeeded", SIZE)
        self._wait(lambda n: _listing(old, live))
        self.assertEqual(self.states[-1]["state"], "completed")


class BadDataAndOutageTests(_WaitCase):
    def test_malformed_listing_is_no_records_not_a_crash(self):
        with self.assertRaisesRegex(RuntimeError, "Download timeout"):
            self._wait(lambda n: ["junk", {"username": "peer", "directories": "x"},
                                  {"username": "peer", "directories": [{"files": ["y", 3]}]}], timeout=30)
        self.assertFalse([line for line in self.log if "Poll error" in line], self.log)

    def test_slskd_down_for_a_while_then_completing_succeeds(self):
        def polls(n):
            if n <= 2:
                raise RuntimeError("slskd GET /transfers/downloads/peer is unreachable")
            return _listing(_rec("Completed, Succeeded", SIZE))
        self._wait(polls)
        self.assertEqual(self.states[-1]["state"], "completed")
        self.assertEqual(sum("Poll error" in line for line in self.log), 2)


class TransferStateUnitTests(unittest.TestCase):
    def test_speed_and_eta_only_when_the_transfer_is_live(self):
        rec = _rec("InProgress", 500, averageSpeed=100.0)
        live = slskd.slskd_transfer_state(REMOTE, rec, progressed=True, last_progress_at=5.0)
        self.assertEqual((live["state"], live["speed_bps"], live["eta_seconds"]), ("transferring", 100.0, 5))
        quiet = slskd.slskd_transfer_state(REMOTE, rec, progressed=False)
        self.assertEqual((quiet["speed_bps"], quiet["eta_seconds"]), (None, None))
        no_speed = slskd.slskd_transfer_state(REMOTE, dict(rec, averageSpeed=0), progressed=True)
        self.assertIsNone(no_speed["eta_seconds"])

    def test_a_failed_reason_is_redacted_before_it_reaches_job_state(self):
        rec = _rec("Completed, Errored", exception="fetch http://u:hunter2@h/x?api_key=hunter2 failed")
        reason = slskd.slskd_transfer_state(REMOTE, rec)["reason"]
        self.assertNotIn("hunter2", reason)
        self.assertIn("failed", reason)

    def test_shape(self):
        state = slskd.slskd_transfer_state(REMOTE, None)
        self.assertEqual(set(state), {"file", "state", "queue_position", "bytes_transferred", "size",
                                      "speed_bps", "eta_seconds", "last_progress_at", "reason"})
        self.assertEqual(state["file"], "01 - One.flac")  # never the peer's full path
        self.assertEqual(state["state"], "queued_at_peer")
        summary = slskd._slskd_summary([state], peer="peer", now=1.0)
        self.assertEqual(set(summary), {"provider", "state", "peer", "updated_at", "reason",
                                        "next_retry_at", "counts", "files"})
        self.assertEqual(set(summary["counts"]), set(slskd.TRANSFER_STATES))


def _search_response():
    return {"username": "peer", "hasFreeUploadSlot": True, "uploadSpeed": 1000, "queueLength": 0,
            "files": [{"filename": f"Music\\Artist - Album\\0{i} - Song {i}.flac", "size": SIZE,
                       "extension": "flac"} for i in (1, 2)]}


class SearchAndQueueTests(unittest.TestCase):
    def setUp(self):
        self.posts = []
        self.states = []
        self.held = []
        self.also_on_post = {}
        self.fail_on_post = {}
        self.answer_201 = False
        self.listing_reads = 0
        for patcher in (module_time(slskd, sleep=mock.Mock()),
                        mock.patch.object(slskd, "SLSKD_API_KEY", "k")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _fake(self, method, path, body=None):
        if method == "POST" and path == "searches":
            return {}
        if path.startswith("searches/") and "includeResponses" in path:
            return {"state": "Completed", "responseCount": 1, "responses": [_search_response()]}
        if path.startswith("searches/"):
            return [_search_response()]
        if method == "GET" and path == "transfers/downloads/peer":
            self.listing_reads += 1
            return _listing(*self.held)
        if method == "POST" and path == "transfers/downloads/peer":
            name = body[0]["filename"]
            self.posts.append(name)
            tid = f"posted-{len(self.posts)}"
            failed = self.fail_on_post.get(name)
            if failed is None:
                # slskd lists the new transfer under a fresh id.
                self.held.append(_rec("Queued, Locally", name=name, id=tid))
            self.held.extend(self.also_on_post.pop(name, []))
            if not self.answer_201:
                return {}  # older slskd / empty body
            if failed is not None:
                return {"enqueued": [], "failed": [{"filename": name, "message": failed}]}
            return {"enqueued": [{"id": tid, "filename": name, "state": "Queued, Locally"}], "failed": []}
        raise AssertionError((method, path))

    def _cancel_against_held(self, username, queued):
        deletes = []

        def req(method, path, body=None):
            if method == "DELETE":
                deletes.append(path.rsplit("/", 1)[1].split("?")[0])
                return {}
            return _listing(*self.held)

        with mock.patch.object(slskd, "_slskd_req", side_effect=req):
            slskd._slskd_cancel_queued_downloads(username, queued, [])
        return sorted(deletes)

    def _run(self):
        with mock.patch.object(slskd, "_slskd_req", side_effect=self._fake):
            return slskd._slskd_search_and_queue("Artist", "Album", "", [], on_state=self.states.append)

    def test_a_file_slskd_already_holds_is_not_queued_twice(self):
        one = "Music\\Artist - Album\\01 - Song 1.flac"
        self.held = [_rec("Queued, Remotely", name=one)]
        username, queued, _expected, _dir = self._run()
        self.assertEqual(username, "peer")
        self.assertEqual(self.posts, ["Music\\Artist - Album\\02 - Song 2.flac"])
        self.assertEqual(sorted(queued), sorted([one, "Music\\Artist - Album\\02 - Song 2.flac"]))
        self.assertEqual(self.states[0]["state"], "searching")

    def test_a_failed_earlier_record_is_queued_again(self):
        self.held = [_rec("Completed, Errored", name="Music\\Artist - Album\\01 - Song 1.flac")]
        self._run()
        self.assertEqual(len(self.posts), 2)

    def test_a_failed_candidate_never_cancels_or_deletes_a_transfer_it_only_followed(self):
        """#889 F1: a file another job (or the user) already queued is followed,
        not owned. When this candidate fails, its cancel must leave that
        transfer alone and its cleanup must never prove that file ours."""
        theirs, mine = ("Music\\Artist - Album\\01 - Song 1.flac",
                        "Music\\Artist - Album\\02 - Song 2.flac")
        self.held = [_rec("Completed, Succeeded", name=theirs, transferred=SIZE, id="t-theirs")]
        self.answer_201 = True  # slskd names the transfer it queued for us
        username, queued, _expected, _dir = self._run()
        self.assertEqual(self.posts, [mine])

        self.assertEqual(self._cancel_against_held(username, queued), ["posted-1"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            album = root / "Artist - Album"
            album.mkdir()
            their_file = album / "01 - Song 1.flac"
            their_file.write_bytes(b"x" * SIZE)  # the other owner's finished file, written just now
            with mock.patch.object(slskd, "DOWNLOADS_ROOT", root), \
                    mock.patch.object(rt, "DOWNLOADS_ALLOWED_ROOTS", (root,)):
                slskd._slskd_cleanup_failed_candidate_files(username, queued, [])
            self.assertTrue(their_file.exists())
        followed = next(q for q in queued if q == theirs)
        self.assertTrue(followed.reused)
        self.assertEqual(followed.queued_at, 0.0)  # no queue time: never proof of ownership
        self.assertGreater(next(q for q in queued if q == mine).queued_at, 0)

    def test_a_same_name_transfer_another_owner_queues_meanwhile_is_never_cancelled(self):
        """#889 review: another owner queues the same file between this job's
        listing and its enqueue. Two new ids for one name prove nothing, so
        a failed candidate cancels neither."""
        one = "Music\\Artist - Album\\01 - Song 1.flac"
        self.also_on_post[one] = [_rec("Queued, Locally", name=one, id="theirs")]
        username, queued, _expected, _dir = self._run()
        self.assertEqual(next(q for q in queued if q == one).transfer_ids, ())
        self.assertEqual(self._cancel_against_held(username, queued), [])  # an empty answer proves nothing

    def test_a_requeued_failed_file_cancels_only_the_new_transfer(self):
        """#889 review: the failed record left from an earlier attempt shares
        the name with the requeued transfer; only the new one is this job's."""
        one = "Music\\Artist - Album\\01 - Song 1.flac"
        self.held = [_rec("Completed, Errored", name=one, id="old-failed")]
        self.answer_201 = True
        username, queued, _expected, _dir = self._run()
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(next(q for q in queued if q == one).transfer_ids, ("posted-1",))
        self.assertEqual(self._cancel_against_held(username, queued), ["posted-1", "posted-2"])

    def test_no_baseline_listing_proves_nothing_and_cancels_nothing(self):
        real = self._fake
        first = []

        def outage_first(method, path, body=None):
            if method == "GET" and path == "transfers/downloads/peer" and not first:
                first.append(1)
                raise RuntimeError("slskd GET → HTTP 503")
            return real(method, path, body)

        with mock.patch.object(slskd, "_slskd_req", side_effect=outage_first):
            username, queued, _e, _d = slskd._slskd_search_and_queue("Artist", "Album", "", [])
        self.assertTrue(all(q.transfer_ids == () for q in queued))
        self.assertEqual(self._cancel_against_held(username, queued), [])

    def test_a_file_slskd_lists_as_failed_in_its_201_is_never_queued_or_waited_on(self):
        """#889 security N1: slskd answers 201 with per-file failures. The file
        it did not queue was still waited on until the stall timeout."""
        one, two = ("Music\\Artist - Album\\01 - Song 1.flac", "Music\\Artist - Album\\02 - Song 2.flac")
        self.answer_201 = True
        self.fail_on_post[one] = "File not shared. api_key=hunter2"
        log = []
        with mock.patch.object(slskd, "_slskd_req", side_effect=self._fake):
            _u, queued, _e, _d = slskd._slskd_search_and_queue("Artist", "Album", "", log)
        self.assertEqual(list(queued), [two])
        warn = [line for line in log if "did not queue" in line]
        self.assertEqual(len(warn), 1)
        self.assertIn("File not shared", warn[0])
        self.assertNotIn("hunter2", " ".join(log))
        # Every file failed: the candidate fails at once, nothing to wait on.
        self.fail_on_post[two] = "Rejected"
        self.held, self.posts = [], []
        with mock.patch.object(slskd, "_slskd_req", side_effect=self._fake), \
                self.assertRaisesRegex(RuntimeError, "Failed to queue any downloads"):
            slskd._slskd_search_and_queue("Artist", "Album", "", [])

    def test_the_enqueued_id_from_slskd_is_the_exact_proof(self):
        self.answer_201 = True
        username, queued, _e, _d = self._run()
        self.assertEqual(sorted(q.transfer_ids for q in queued), [("posted-1",), ("posted-2",)])
        self.assertEqual(self.listing_reads, 1)  # the baseline only: no listing diff needed

    def test_an_empty_enqueue_body_proves_nothing_and_cancels_nothing(self):
        """#889 review round 3: without slskd's own answer no transfer is ours,
        even one that is the only new same-named transfer in the listing."""
        log = []
        with mock.patch.object(slskd, "_slskd_req", side_effect=self._fake):
            username, queued, _e, _d = slskd._slskd_search_and_queue("Artist", "Album", "", log)
        self.assertEqual([q.transfer_ids for q in queued], [(), ()])
        self.assertEqual(self.listing_reads, 1)  # the duplicate-guard read only
        self.assertEqual(self._cancel_against_held(username, queued), [])
        self.assertTrue(any("will not be cancelled or cleaned up" in line for line in log), log)

    def test_a_foreign_transfer_appearing_around_an_empty_answer_is_never_cancelled_or_deleted(self):
        """#889 review round 3: slskd silently drops our enqueue and answers
        with an empty body while another caller queues the same file. The one
        new same-named transfer in the listing is theirs."""
        one = "Music\\Artist - Album\\01 - Song 1.flac"
        self.fail_on_post[one] = "dropped"  # ours never appears in the listing
        self.also_on_post[one] = [_rec("Queued, Locally", name=one, id="theirs")]
        username, queued, _e, _d = self._run()
        mine = next(q for q in queued if q == one)
        self.assertEqual(mine.transfer_ids, ())
        self.assertNotIn("theirs", self._cancel_against_held(username, queued))
        with tempfile.TemporaryDirectory() as tmp:
            dl = Path(tmp)
            theirs = dl / "Artist - Album" / "01 - Song 1.flac"
            theirs.parent.mkdir(parents=True)
            theirs.write_bytes(b"x" * SIZE)
            mine.local_path = str(theirs)  # even if a path were reported
            with mock.patch("backend.slskd._unlink_proven_under", return_value=True) as unlink:
                cleanup_failed_candidate_files(dl, username, [mine], [".flac"], [], [dl])
            unlink.assert_not_called()
            self.assertTrue(theirs.exists())

    def test_with_an_enqueued_id_a_concurrent_same_name_transfer_is_left_alone(self):
        """The known limit of the listing diff: another owner's same-named
        transfer appears in the same window. slskd's own answer names ours."""
        one = "Music\\Artist - Album\\01 - Song 1.flac"
        self.answer_201 = True
        self.also_on_post[one] = [_rec("Queued, Locally", name=one, id="theirs")]
        username, queued, _e, _d = self._run()
        self.assertEqual(next(q for q in queued if q == one).transfer_ids, ("posted-1",))
        self.assertEqual(self._cancel_against_held(username, queued), ["posted-1", "posted-2"])

    def test_rate_limited_search_start_is_retried_with_a_next_retry_time(self):
        """The real request path: slskd's 429 body is never echoed, so the
        status alone must mark the search slot busy (it never matched before)."""
        attempts = []

        class _Stop(Exception):
            pass

        def opened(provider, req, timeout=None):
            attempts.append(req.get_method())
            if len(attempts) == 1:
                raise urllib.error.HTTPError(req.full_url, 429, "busy", {}, io.BytesIO(b"secret body"))
            raise _Stop()

        event = mock.Mock()
        event.wait.return_value = False
        with mock.patch.object(slskd.provider_boundary, "opened", side_effect=opened):
            with self.assertRaises(RuntimeError):  # _Stop surfaces as "unreachable"
                slskd._slskd_search_and_queue("A", "B", "", [], busy_retries=3, cancel_event=event,
                                              on_state=self.states.append)
        self.assertEqual(attempts, ["POST", "POST"])
        event.wait.assert_called_once_with(10)
        retry = [s for s in self.states if s["next_retry_at"]]
        self.assertTrue(retry)
        self.assertEqual(retry[0]["state"], "searching")


if __name__ == "__main__":
    unittest.main()
