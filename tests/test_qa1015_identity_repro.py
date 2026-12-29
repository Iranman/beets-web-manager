"""QA repro (PR #1015): name -> MBID mapping must not hand one artist's
verified MBID (and photo) to a different artist whose name normalises to the
same key."""
import unittest
from unittest import mock

import backend.artwork_service as aws
from tests.test_projected_reads import _Adapter
from backend.beets_adapter import StockBeetsLibrary

X = "11111111-1111-1111-1111-111111111111"


def ident(albums, name):
    with mock.patch.object(aws, "lib", StockBeetsLibrary(_Adapter([], albums, True))):
        return aws._artist_library_identity(name)


class NameKeyCollision(unittest.TestCase):
    def test_non_latin_names_do_not_share_an_identity(self):
        albums = [{"id": 1, "albumartist": "Кино", "artpath": "/m/k.jpg", "mb_albumartistid": X},
                  {"id": 2, "albumartist": "ДДТ", "artpath": "/m/d.jpg"}]
        self.assertEqual(ident(albums, "ДДТ"), ("", ""))

    def test_punctuation_only_difference_does_not_share_identity(self):
        albums = [{"id": 1, "albumartist": "M.I.A.", "artpath": "/m/a.jpg", "mb_albumartistid": X},
                  {"id": 2, "albumartist": "MIA", "artpath": ""}]
        self.assertEqual(ident(albums, "MIA"), ("", ""))


if __name__ == "__main__":
    unittest.main()
