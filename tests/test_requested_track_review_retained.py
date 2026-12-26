"""A requested-track download whose fingerprint gets a REVIEW verdict (not
REJECT) must be kept staged for review, never deleted as wrong audio.

Production case (job bd0e9532, v0.19.0): "The Big Blue" by The Brookes
Brothers was requested as MB recording 8c2f0a71 (the B-side recording on the
"In Your Eyes / The Big Blue" single, 293000 ms, no ISRC). AcoustID named
recording 0e7cb5be at 97% -- same title and artist, 292402 ms, the album
recording (ISRC GBKBH1142001). MusicBrainz has no merge, shared ISRC or work
link proving they are one recording, so the canonical verifier returns REVIEW
("a different MusicBrainz recording of the same song"). The download gate
used to delete that file and report "no usable copy".

Candidates below are recorded from MusicBrainz/AcoustID facts; no network.
"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

acq = acoustid_service = None

WANTED = "8c2f0a71-a1c1-491f-8285-87af9d73f943"
ALBUM_TWIN = "0e7cb5be-36c2-40ae-916c-d72c10138cdc"
ALBUM_RG = "45c8abb7-1efc-43ee-8642-39093a7c34b1"
TRACK = {"title": "The Big Blue", "artist": "The Brookes Brothers", "track": 2, "mb_trackid": WANTED}


def setUpModule():
    global acq, acoustid_service
    import app  # noqa: F401  -- loads the module family in order
    import backend.acquisition_service as acq
    import backend.acoustid_service as acoustid_service


def _real_identity(candidates):
    """_playlist_download_match with the real identity decision on fixed hits."""
    def match(path_value, artist, title, mbid="", expected_duration_ms=None):
        identity = acoustid_service._audio_identity_decision(
            path_value, expected_artist=artist, expected_title=title,
            expected_mb_trackid=mbid, acoustid_candidates=candidates,
            expected_duration_ms=expected_duration_ms)
        return {"ok": identity["final_action"] == "accept", "title_score": 1.0,
                "artist_score": 1.0, "identity": identity}
    return match


def _hit(rec, title, score=0.97):
    return {"mb_trackid": rec, "title": title, "artist": "The Brookes Brothers",
            "mb_releasegroupid": ALBUM_RG, "score": score, "acoustid_id": "aid", "sources": 10}


class RequestedTrackReviewVerdict(unittest.TestCase):
    def _run(self, candidates):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        f = Path(tmp.name) / "02 The Big Blue.mp3"
        f.write_bytes(b"x")
        deleted = []

        def _del(p):
            deleted.append(p)
            Path(p).unlink()

        with mock.patch.object(acq, "_playlist_download_match", side_effect=_real_identity(candidates)), \
                mock.patch.object(acq, "_playlist_download_audio_allowed", return_value=True), \
                mock.patch.object(acq, "_playlist_stamp_download_tags"), \
                mock.patch.object(acq.composite_workflows, "delete_file", side_effect=_del):
            try:
                result = acq._validate_wanted_download_identity_before_import(tmp.name, [TRACK], [])
            except RuntimeError as ex:
                result = ex
        return f, deleted, result

    def test_same_song_other_recording_is_retained_not_imported(self):
        f, deleted, result = self._run([_hit(ALBUM_TWIN, "The Big Blue")])
        verified, undelivered, deferred = result
        self.assertEqual(verified, [], "a different recording must never auto-import")
        self.assertEqual([t["title"] for t in undelivered], ["The Big Blue"])
        self.assertEqual(deferred, [str(f)])
        self.assertTrue(f.exists())
        self.assertEqual(deleted, [])

    def test_ambiguous_top_tier_is_retained(self):
        f, deleted, result = self._run([_hit(ALBUM_TWIN, "The Big Blue"), _hit("other", "In Your Eyes")])
        self.assertEqual(result[0], [])
        self.assertTrue(f.exists())
        self.assertEqual(deleted, [])

    def test_remix_is_still_rejected_and_deleted(self):
        f, deleted, result = self._run([_hit(ALBUM_TWIN, "The Big Blue (VIP Remix)")])
        self.assertIsInstance(result, RuntimeError)
        self.assertFalse(f.exists())
        self.assertEqual(len(deleted), 1)

    def test_requested_recording_still_accepts(self):
        f, deleted, result = self._run([_hit(WANTED, "The Big Blue")])
        self.assertEqual([t["title"] for t in result[0]], ["The Big Blue"])
        self.assertEqual(deleted, [])


if __name__ == "__main__":
    unittest.main()
