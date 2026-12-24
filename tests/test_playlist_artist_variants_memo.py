"""The playlist index memoizes artist-name variants per distinct artist for
one build (perf/playlist-artist-variants); every item's text variants must be
exactly what they were without the memo."""
import unittest
from unittest import mock

import backend.playlist_service as ps


class _Item:
    def __init__(self, artist, title, albumartist="", path=""):
        self.artist, self.title, self.albumartist, self.path = artist, title, albumartist, path


ARTISTS = [
    "Beyoncé", "BEYONCÉ", "beyonce", "Sigur Rós", "Ünïcødé Ärtist", "Ｆｕｌｌｗｉｄｔｈ", "ΑΒΓ",
    "Drake feat. Rihanna", "Drake ft. Rihanna", "Drake Featuring Rihanna", "Drake (feat. Rihanna)",
    "Simon & Garfunkel", "Simon and Garfunkel", "AC/DC", "Earth, Wind & Fire", "Tyler, The Creator",
    "Artist [Canal Oficial]", "Artist - Topic", "  padded  ", "", None,
    "x" * 300 + " (" + "y" * 150 + ")",
]


def _items():
    out = []
    for i, artist in enumerate(ARTISTS):
        out.append(_Item(artist, f"Song {i}", path=f"/music/A/{i:02d} Other - Song {i}.flac"))
        out.append(_Item(artist, "Them & Us - Title (feat. Guest)", albumartist="Various Artists",
                         path="/music/B/01 Track.flac"))
        out.append(_Item("Someone", "Title", albumartist=artist, path=""))
    return out * 2  # repeats: the memo is hit, not just filled


class ArtistVariantMemoTests(unittest.TestCase):
    def test_variants_equal_with_and_without_memo(self):
        memo = {}
        for item in _items():
            self.assertEqual(ps._playlist_item_text_variants(item, memo), ps._playlist_item_text_variants(item),
                             (item.artist, item.albumartist, item.title))

    def test_index_computes_each_artist_once_and_is_unchanged(self):
        from backend.beets_adapter import StockBeetsLibrary
        from backend.library_cache import library_cache
        rows = [{"id": n, "artist": it.artist, "albumartist": it.albumartist, "title": it.title, "path": it.path}
                for n, it in enumerate(_items(), 1)]

        class _Ad:
            def get_fields(self, entity, fields):
                return [dict(r) for r in rows]

        def build():
            library_cache.invalidate()
            with mock.patch.object(ps, "lib", StockBeetsLibrary(_Ad())), \
                    mock.patch.object(ps, "_playlist_library_signature", return_value=(1, 1)):
                return ps._playlist_library_index()
        self.addCleanup(library_cache.invalidate)
        real = ps._playlist_artist_name_variants
        calls = []
        with mock.patch.object(ps, "_playlist_artist_name_variants", lambda v: (calls.append(v), real(v))[1]):
            memoized = build()
        self.assertEqual(len(calls), len(set(calls)))  # once per distinct artist text
        # Without the memo (every call computes): the same index.
        orig = ps._playlist_item_text_variants
        with mock.patch.object(ps, "_playlist_item_text_variants", lambda item, memo=None: orig(item)):
            plain = build()
        self.assertEqual(memoized, plain)


if __name__ == "__main__":
    unittest.main()
