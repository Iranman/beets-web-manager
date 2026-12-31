"""QA repro (PR #1015): a DNS outage (provider unreachable) must be a
transient (1 h) miss, not a definitive 7-day miss."""
import socket, tempfile, unittest
from pathlib import Path
from unittest import mock
import backend.artwork_service as aws

MBID = "0383dadf-2a4e-4d10-a46a-e9e041da8eb3"


class DnsDown(unittest.TestCase):
    def test_dns_failure_is_transient(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(aws, "ARTIST_IMAGE_CACHE_DIR", Path(tmp)), \
                mock.patch.object(aws, "_ARTIST_PHOTO_INTERVALS", {}), \
                mock.patch("backend.security.socket.getaddrinfo", side_effect=socket.gaierror(-3, "Temporary failure in name resolution")):
            self.assertEqual(aws._fetch_verified_artist_photo(MBID), {})
            meta = aws._artist_photo_meta(MBID)
            self.assertTrue(meta["miss"])
            self.assertTrue(meta["transient"], meta)


if __name__ == "__main__":
    unittest.main()
