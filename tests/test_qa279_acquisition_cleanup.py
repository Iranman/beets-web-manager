"""QA #279: failed/cancelled SLSKD candidate cleanup through the real
start_album_download job (faked slskd HTTP, no network).

slskd layouts (slskd source, Options.cs / DownloadService.cs):
- completed files: <downloads>/${SOURCE_DIRECTORY}/<file>  (default pattern,
  every release 0.21 - 0.26 and master; no username folder)
- 0.26+ incomplete: <incomplete>/<username>/<full remote dir>/<file>
"""
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tests._module_time import module_time

import backend.acquisition_service as acq
import backend.app_runtime as rt
import backend.slskd_service as slskd
from backend.slskd import QueuedRemote

REMOTES = ["Music\\Album\\01.flac", "Music\\Album\\02.flac"]


def _touch(p: Path, data: bytes = b"x") -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


class _CancelOnWait(threading.Event):
    def wait(self, timeout=None):
        self.set()
        return True


import os


@unittest.skipUnless(hasattr(os, "O_NOFOLLOW") and os.unlink in os.supports_dir_fd,
                     "the proven unlink needs dir_fd support")
class FailedCandidateCleanupE2E(unittest.TestCase):
    def _run(self, dl, wait_effect, event=None, reported=None):
        """``reported``: remote name -> the local file slskd reports for this
        candidate's transfer of it (#889 review: cleanup deletes only that)."""
        # Like the real _slskd_search_and_queue: queued size, queue time and the
        # proven slskd transfer id per file (#277, #889).
        queued = [QueuedRemote(r, 1, time.time() - 60) for r in REMOTES]
        for i, q in enumerate(queued):
            q.transfer_ids = (f"t{i}",)
        reported = reported or {}
        listing = {"username": "peer", "directories": [{"files": [
            dict({"id": f"t{i}", "filename": r, "state": "InProgress"},
                 **({"localFilename": str(reported[r])} if r in reported else {}))
            for i, r in enumerate(REMOTES)]}]}

        def slskd_req(method, path, *_a, **_k):
            return listing if method == "GET" and path.startswith("transfers/downloads/") else {}
        searches = [("peer", queued,str(dl / "peer" / "Music" / "Album"), "Music\\Album")]

        def search(*_a, **_k):
            if searches:
                return searches.pop(0)
            raise RuntimeError("no more candidates")

        patches = [
            mock.patch.object(rt, "DOWNLOADS_ALLOWED_ROOTS", (dl,)),
            mock.patch.object(rt, "TORRENT_SOURCE_ROOTS", ()),
            mock.patch.object(slskd, "DOWNLOADS_ROOT", dl),
            mock.patch.object(acq, "jobs"),
            mock.patch.object(acq, "_slskd_search_and_queue", side_effect=search),
            mock.patch.object(slskd, "_slskd_req", side_effect=slskd_req),
            module_time(slskd, sleep=mock.Mock()),
            module_time(acq, sleep=mock.Mock()),
            mock.patch.object(acq, "_slskd_fallback_methods", return_value=["ytdlp"]),
            mock.patch.object(acq, "slskd_configured", return_value=True),
            mock.patch.object(acq, "_direct_source_unavailable_reason", return_value=""),
            mock.patch.object(acq, "_ytdlp_album_download", side_effect=RuntimeError("fell back")),
        ]
        if wait_effect is not None:
            patches.append(mock.patch.object(acq, "_slskd_wait_downloads", side_effect=wait_effect))
        started = [p.start() for p in patches]
        self.addCleanup(lambda: [p.stop() for p in reversed(patches)])
        body, _ = acq.start_album_download({
            "artist": "A", "album": "Album", "method": "slskd",
            "auto_import": False, "try_source_fallback": True,
        })
        self.assertTrue(body["ok"], body)
        job_fn = started[3].start_python.call_args[0][0]
        log = []
        try:
            job_fn(log, event or threading.Event())
        except Exception:
            pass
        return log

    def test_peer_folder_layout_is_cleaned(self):
        with tempfile.TemporaryDirectory() as tmp:
            dl = Path(tmp).resolve()
            own = [_touch(dl / "peer" / "Music" / "Album" / n) for n in ("01.flac", "02.flac")]
            other = _touch(dl / "Album" / "01.flac", b"x")  # same name, same size, fresh
            log = self._run(dl, RuntimeError("stalled"), reported=dict(zip(REMOTES, own)))
            for p in own:
                self.assertFalse(p.exists(), (p, log))
            self.assertTrue(other.exists(), log)

    def test_slskd_default_layout_own_files_are_cleaned(self):
        """slskd's default destination ${SOURCE_DIRECTORY}: <dl>/Album/<file>."""
        with tempfile.TemporaryDirectory() as tmp:
            dl = Path(tmp).resolve()
            own = [_touch(dl / "Album" / n) for n in ("01.flac", "02.flac")]
            log = self._run(dl, RuntimeError("stalled"), reported=dict(zip(REMOTES, own)))
            for p in own:
                self.assertFalse(p.exists(), (p, [l for l in log if "slskd" in str(l)]))

    def test_nothing_is_cleaned_when_slskd_reports_no_local_path(self):
        """#889 review: the layout guess is no proof; without slskd's own path
        for an owned transfer the files are left and logged."""
        with tempfile.TemporaryDirectory() as tmp:
            dl = Path(tmp).resolve()
            files = [_touch(dl / "Album" / n) for n in ("01.flac", "02.flac")]
            files += [_touch(dl / "peer" / "Music" / "Album" / n) for n in ("01.flac", "02.flac")]
            log = self._run(dl, RuntimeError("stalled"))
            for p in files:
                self.assertTrue(p.exists(), (p, log))
            self.assertTrue(any("in place" in str(line) for line in log), log)

    def test_cancel_still_cleans_peer_folder(self):
        """Cancel during the transfer wait (real _slskd_wait_downloads where it
        accepts cancel_event, i.e. with #271; else a wait that raises)."""
        import inspect
        with tempfile.TemporaryDirectory() as tmp:
            dl = Path(tmp).resolve()
            own = _touch(dl / "peer" / "Music" / "Album" / "01.flac")
            other = _touch(dl / "Album" / "02.flac", b"another download")
            has_cancel = "cancel_event" in inspect.signature(slskd._slskd_wait_downloads).parameters
            event = _CancelOnWait() if has_cancel else threading.Event()

            def wait(*_a, **_k):
                event.set()
                raise RuntimeError("cancelled")

            with mock.patch.object(acq, "_slskd_cleanup_failed_candidate_files",
                                   wraps=acq._slskd_cleanup_failed_candidate_files) as spy:
                log = self._run(dl, None if has_cancel else wait, event, reported={REMOTES[0]: own})
            spy.assert_called_once()
            self.assertFalse(own.exists(), log)
            self.assertTrue(other.exists(), log)


if __name__ == "__main__":
    unittest.main()
