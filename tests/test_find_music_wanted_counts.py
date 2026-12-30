"""Every Lidarr wanted row is on the Find Music list or counted with a reason.

v0.30.0 production: 50,613 wanted albums gave 47,850 Lidarr rows. 1,732 rows
had silently absorbed another release group with the same artist and title
(an album and its title single, a remix single): the text fallback read the
release group only from a local album, so two Lidarr-only rows always matched.
"""
import unittest
from unittest import mock

import app as app_module  # noqa: F401  -- loads the module family in order
import backend.acquisition_service as acq

RG_ALBUM = "aaaaaaaa-0000-0000-0000-000000000001"
RG_SINGLE = "aaaaaaaa-0000-0000-0000-000000000002"
RG_OWNED = "aaaaaaaa-0000-0000-0000-000000000003"
RG_ON_DISK = "aaaaaaaa-0000-0000-0000-000000000004"


def _wanted(lidarr_id, album, rgid):
    return {"artist": "2Pac", "album": album, "year": "1995", "lidarr_id": lidarr_id, "mb_albumid": "",
            "mb_releasegroupid": rgid, "mb_url": "", "monitored": True, "track_count": 0, "mb_release_id": ""}


def _local(album, rgid, album_id, **extra):
    tracks = [{"disc": 1, "track": n, "tracktotal": 3, "disctotal": 1, "ok": True, "missing": False}
              for n in (1, 2, 3)]
    row = {"albumartist": "2Pac", "album": album, "year": 1995, "album_id": album_id,
           "aldir": f"/music/2Pac/{album}", "mb_albumid": f"bbbbbbbb-0000-0000-0000-00000000000{album_id}",
           "mb_releasegroupid": rgid, "track_count": 3, "tracks": tracks}
    row.update(extra)
    return row


def _build(albums, wanted):
    library = {"ok": True, "artists": [{"name": "2Pac", "albums": albums}]}
    with mock.patch.object(acq, "get_library_payload", return_value=library), \
            mock.patch.object(acq, "settle_lidarr_search_claims"), \
            mock.patch.object(acq, "_acq_fetch_lidarr_wanted", return_value=(wanted, "")):
        return acq._build_acquisition_queue_payload()


class WantedCountsTests(unittest.TestCase):
    def test_same_titled_release_groups_stay_separate_rows(self):
        payload = _build([], [_wanted(1, "Me Against the World", RG_ALBUM),
                              _wanted(2, "Me Against the World", RG_SINGLE)])
        keys = sorted(row["key"] for row in payload["items"])
        self.assertEqual(keys, [f"rg:{RG_ALBUM}", f"rg:{RG_SINGLE}"])
        for row in payload["items"]:  # each row searches its own Lidarr album
            self.assertEqual(row["key"], f"rg:{row['wanted']['mb_releasegroupid']}")
        self.assertEqual(sum(payload["wanted_hidden"].values()), 0)

    def test_every_wanted_row_is_shown_or_counted(self):
        albums = [_local("Owned", RG_OWNED, 1),
                  _local("On Disk", RG_ON_DISK, 2, not_imported=1, track_count=2,  # files Review imports
                         tracks=[{"disc": 1, "track": n, "ok": True, "missing": False} for n in (1, 2)])]
        wanted = [_wanted(1, "Me Against the World", RG_ALBUM),
                  _wanted(2, "Owned", RG_OWNED),
                  _wanted(3, "On Disk", RG_ON_DISK),
                  _wanted(4, "No ID", "")]
        payload = _build(albums, wanted)
        hidden = payload["wanted_hidden"]
        self.assertEqual(hidden["in_library"], 1)
        self.assertEqual(hidden["awaiting_import"], 1)
        self.assertEqual(hidden["no_release_group"], 1)
        shown = sum(1 for row in payload["items"] if "lidarr" in row["sources"])
        self.assertEqual(shown, 1)
        self.assertEqual(shown + sum(hidden.values()), len(wanted))


if __name__ == "__main__":
    unittest.main()
