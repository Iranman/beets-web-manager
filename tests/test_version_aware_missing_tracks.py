"""A different version of a song never fills the original's slot.

Missing-music detection across editions (WB-01 Find Music): an instrumental,
live, a cappella, remix or clean file is a different MusicBrainz recording.
Before this fix a title-containment or bracket-stripped title match let such a
file count as the original (and the reverse), so a missing recording was shown
as owned and never requested. Synthetic data only.
"""
import unittest
from unittest import mock

from backend.acquisition_service import _wanted_tracks_satisfied_by_names
from backend.matching.recording import version_markers
from backend.matching.track_alignment import summarize_mb_track_alignment
from backend.slskd_service import _slskd_file_wanted_match_score
import backend.matching_service as ms


def _want(track, title, disc=1):
    return [{"disc": disc, "track": track, "title": title}]


def _mb(disc, track, title, rid=""):
    return {"disc": disc, "track": track, "title": title, "mb_trackid": rid}


def _item(item_id, disc, track, title, rid=""):
    return {"id": item_id, "disc": disc, "track": track, "title": title,
            "path": f"/music/A/B/{track:02d} {title}.flac", "filename": f"{track:02d} {title}.flac",
            "mb_trackid": rid, "length": 0}


class VersionMarkerTests(unittest.TestCase):
    def test_a_cappella_and_clean_are_version_markers(self):
        self.assertEqual(version_markers("In da Club (a cappella)"), frozenset({"acappella"}))
        self.assertEqual(version_markers("In Da Club (Acapella)"), frozenset({"acappella"}))
        self.assertEqual(version_markers("In Da Club (Clean)"), frozenset({"clean"}))
        self.assertEqual(version_markers("In Da Club (Explicit)"), frozenset())


class WantedFileMatchTests(unittest.TestCase):
    def test_other_version_with_the_same_track_number_is_rejected(self):
        for name in ("03 - In Da Club (Instrumental).flac", "03 - In Da Club (Live).flac",
                     "03 - In da Club (a cappella).flac", "01-03 - In Da Club (Remix).flac",
                     "03 - In Da Club (Clean).flac"):
            with self.subTest(name=name):
                self.assertFalse(_slskd_file_wanted_match_score(name, _want(3, "In Da Club"))["ok"])

    def test_original_does_not_fill_a_remix_slot(self):
        self.assertFalse(_slskd_file_wanted_match_score(
            "20 - P.I.M.P..flac", _want(20, "P.I.M.P. (Snoop Dogg remix)"))["ok"])
        self.assertEqual(_wanted_tracks_satisfied_by_names(
            ["20 - P.I.M.P..flac"], _want(20, "P.I.M.P. (Snoop Dogg remix)")), [])

    def test_same_version_still_matches(self):
        self.assertTrue(_slskd_file_wanted_match_score(
            "20 - P.I.M.P. (Snoop Dogg remix).flac", _want(20, "P.I.M.P. (Snoop Dogg remix)"))["ok"])
        self.assertTrue(_slskd_file_wanted_match_score(
            "20 - In da Club (instrumental).flac", _want(20, "In da Club (instrumental)"))["ok"])
        # Explicit is the default version, not a different recording.
        self.assertTrue(_slskd_file_wanted_match_score(
            "03 - In Da Club (Explicit).flac", _want(3, "In Da Club"))["ok"])
        self.assertTrue(_slskd_file_wanted_match_score("03 - In Da Club.flac", _want(3, "In Da Club"))["ok"])


class EditionCompletenessTests(unittest.TestCase):
    def _align(self, items, tracks):
        return summarize_mb_track_alignment(items, tracks, match_fn=ms._version_aware_album_track_match,
                                            threshold=ms._MB_TRACK_PREFLIGHT_MATCH_THRESHOLD,
                                            repair_threshold=ms._MB_TRACK_REPAIR_MATCH_THRESHOLD)

    def test_instrumental_file_does_not_own_the_original_position(self):
        tracks = [_mb(1, 3, "In da Club"), _mb(1, 4, "P.I.M.P.")]
        result = self._align([_item(1, 1, 20, "In Da Club (Instrumental)")], tracks)
        self.assertEqual([m["title"] for m in result["missing"]], ["In da Club", "P.I.M.P."])
        self.assertEqual(result["extra_count"], 1)

    def test_selected_edition_extras_are_missing_and_originals_present(self):
        # 19 owned tracks against a 21-track edition with a remix and a single version.
        items = [_item(i, 1, i, "P.I.M.P." if i == 4 else f"Song {i}") for i in range(1, 20)]
        tracks = ([_mb(1, i, "P.I.M.P." if i == 4 else f"Song {i}") for i in range(1, 20)]
                  + [_mb(1, 20, "P.I.M.P. (Snoop Dogg remix)"), _mb(1, 21, "In da Hood (single version)")])
        result = self._align(items, tracks)
        self.assertEqual([m["track"] for m in result["missing"]], [20, 21])
        self.assertEqual(result["in_library"], 19)

    def test_version_file_still_fills_its_own_position(self):
        tracks = [_mb(1, 3, "In da Club"), _mb(1, 20, "In da Club (instrumental)")]
        result = self._align([_item(1, 1, 3, "In Da Club"), _item(2, 1, 20, "In Da Club (Instrumental)")], tracks)
        self.assertEqual(result["missing"], [])

    def test_album_name_in_a_filename_style_title_is_not_a_version(self):
        # "live" here is part of the album name, not the song.
        tracks = [_mb(1, 5, "Hell"), _mb(1, 8, "Wild for the Night")]
        items = [_item(1, 1, 5, "Some Artist - LONG.LIVE.ALBUM - 05 - Hell"),
                 _item(2, 1, 8, "Some Artist - LONG.LIVE.ALBUM - 08 - Wild for the Night")]
        self.assertEqual(self._align(items, tracks)["missing"], [])

    def test_studio_files_do_not_own_live_positions(self):
        tracks = [_mb(1, 1, "Duck and Run (live)"), _mb(1, 2, "Kryptonite")]
        items = [_item(1, 1, 3, "Band - Album - 03 - Duck and Run"), _item(2, 1, 1, "Band - Album - 01 - Kryptonite")]
        result = self._align(items, tracks)
        self.assertEqual([m["title"] for m in result["missing"]], ["Duck and Run (live)"])

    def test_recording_id_match_is_not_second_guessed_by_title(self):
        tracks = [_mb(1, 3, "In da Club", "rec-1")]
        result = self._align([_item(1, 1, 3, "In Da Club (Clean)", "rec-1")], tracks)
        self.assertEqual(result["missing"], [])

    def test_completeness_uses_the_version_aware_matcher(self):
        album = {"album": "A", "albumartist": "B", "mb_albumid": "11111111-1111-1111-1111-111111111111",
                 "mb_releasegroupid": "", "year": 2003}
        mb = {"ok": True, "tracks": [_mb(1, 3, "In da Club"), _mb(1, 4, "P.I.M.P.")]}
        rows = [_item(1, 1, 20, "In Da Club (Instrumental)")]
        with mock.patch.object(ms.composite_workflows, "get_album", return_value=album), \
                mock.patch.object(ms.composite_workflows, "find_all_items_by_album_id", return_value=rows), \
                mock.patch.object(ms, "_fetch_mb_release_tracklist", return_value=mb), \
                mock.patch.object(ms, "_album_item_abs_path", return_value=""):
            comp = ms._album_mb_completeness(1)
        self.assertEqual([m["track"] for m in comp["missing"]], [3, 4])


class QaOwnedFilesStayOwnedTests(unittest.TestCase):
    """QA (#944): the version rule must not mark a file the user owns as missing."""

    def _align(self, items, tracks):
        return summarize_mb_track_alignment(items, tracks, match_fn=ms._version_aware_album_track_match,
                                            threshold=ms._MB_TRACK_PREFLIGHT_MATCH_THRESHOLD,
                                            repair_threshold=ms._MB_TRACK_REPAIR_MATCH_THRESHOLD)

    def test_marker_word_before_a_dash_in_the_song_title_is_kept(self):
        tracks = [_mb(1, 1, "Live Wire - Part 2"), _mb(1, 2, "Other")]
        items = [_item(1, 1, 1, "Live Wire - Part 2"), _item(2, 1, 2, "Other")]
        self.assertEqual(self._align(items, tracks)["missing"], [])

    def test_original_mix_is_the_original(self):
        self.assertEqual(version_markers("Midnight (Original Mix)"), frozenset())
        self.assertEqual(version_markers("Midnight (Club Mix)"), frozenset({"remix"}))
        self.assertTrue(_slskd_file_wanted_match_score("01 - Midnight (Original Mix).mp3", _want(1, "Midnight"))["ok"])

    def test_a_capella_spelled_as_two_words(self):
        self.assertEqual(version_markers("In Da Club (A Capella)"), frozenset({"acappella"}))
        self.assertTrue(_slskd_file_wanted_match_score(
            "01 - In Da Club (A Capella).flac", _want(1, "In da Club (a cappella)"))["ok"])
        self.assertFalse(_slskd_file_wanted_match_score(
            "01 - In Da Club (A Capella).flac", _want(1, "In da Club"))["ok"])


class QaFeatAndLiveAlbumTests(unittest.TestCase):
    """QA (#944 follow-up): feat. credits and live albums must not hide owned tracks."""

    def _align(self, items, tracks, secondary_types=()):
        return summarize_mb_track_alignment(
            items, tracks, match_fn=ms._version_match_fn_for_release({"release_group_secondary_types": list(secondary_types)}),
            threshold=ms._MB_TRACK_PREFLIGHT_MATCH_THRESHOLD, repair_threshold=ms._MB_TRACK_REPAIR_MATCH_THRESHOLD)

    def test_featured_artist_name_is_not_a_version(self):
        self.assertEqual(version_markers("Solo (feat. Clean Bandit)"), frozenset())
        self.assertEqual(version_markers("Song [ft. Live Remix Crew]"), frozenset())
        self.assertEqual(version_markers("Song featuring DJ Mix - Live"), frozenset({"live"}))
        self.assertEqual(version_markers("Song (feat. X) [Remix]"), frozenset({"remix"}))
        self.assertEqual(version_markers("Song (with Clean Bandit)"), frozenset())
        self.assertTrue(_slskd_file_wanted_match_score(
            "01 - Solo (feat. Clean Bandit).flac", _want(1, "Solo"))["ok"])
        tracks = [_mb(1, 1, "Solo (feat. Demi Lovato)"), _mb(1, 2, "Other")]
        items = [_item(1, 1, 1, "Solo (feat. Clean Bandit)"), _item(2, 1, 2, "Other")]
        self.assertEqual(self._align(items, tracks)["missing"], [])

    def test_live_album_tracks_without_suffix_are_owned_by_live_files(self):
        tracks = [_mb(1, 1, "Kryptonite"), _mb(1, 2, "Loser")]
        items = [_item(1, 1, 1, "Kryptonite (Live)"), _item(2, 1, 2, "Loser")]
        self.assertEqual(self._align(items, tracks, ["Live"])["missing"], [])
        # On a studio release a live file still does not own the studio position.
        self.assertEqual([m["title"] for m in self._align(items, tracks)["missing"]], ["Kryptonite"])

    def test_live_album_still_separates_other_versions(self):
        tracks = [_mb(1, 1, "Kryptonite"), _mb(1, 2, "Loser")]
        items = [_item(1, 1, 1, "Kryptonite (Live Instrumental)"), _item(2, 1, 2, "Loser")]
        self.assertEqual([m["title"] for m in self._align(items, tracks, ["Live"])["missing"]], ["Kryptonite"])

    def test_single_version_is_a_distinct_version(self):
        self.assertEqual(version_markers("In da Hood (Single Version)"), frozenset({"single"}))
        self.assertEqual(version_markers("Single Ladies"), frozenset())
        self.assertFalse(_slskd_file_wanted_match_score(
            "21 - In da Hood.flac", _want(21, "In da Hood (single version)"))["ok"])
        tracks = [_mb(1, 1, "In da Hood (single version)")]
        self.assertEqual(len(self._align([_item(1, 1, 1, "In da Hood")], tracks)["missing"]), 1)


if __name__ == "__main__":
    unittest.main()
