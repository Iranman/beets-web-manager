"""Import target preview = the destination Beets computes (plugin 1.30.0).

Both layers over a real temporary Beets Library and the real webmanager
plugin (Flask test client, no mocks of Beets): the plugin's
``POST /webmanager/destination_preview`` and Web Manager's
``_build_import_target_preview``. Each "matches Beets" case previews first,
then adds the same metadata to the library as a real album and compares with
that item's own ``Item.destination()``.
"""
import os
import shutil
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

from beets import config as beets_config
from beets.library import Item, Library
from beetsplug.web import app as beets_web_app
from beetsplug.webmanager import WebManagerPlugin
from beetsplug.webmanager.auth import set_api_key

import backend.import_service as import_service
from backend.beets_adapter import BeetsAdapter, BeetsAdapterError, BeetsAdapterNotFoundError

RG = "11111111-1111-4111-8111-111111111111"
REL = "44444444-4444-4444-8444-444444444444"
ARTIST_ID = "22222222-2222-4222-8222-222222222222"
VA_ID = "89ad4ac3-39f7-470e-963a-56509c546377"
ALBUM = {"albumartist": "112", "albumartist_credit": "112", "mb_albumartistid": ARTIST_ID,
         "album": "Forever", "year": 2020, "mb_releasegroupid": RG, "mb_albumid": REL}
JAYZ = {**ALBUM, "albumartist": "Jay-Z", "albumartist_credit": "JAY-Z", "album": "The Blueprint"}
TRACKS = [{"title": "Intro", "track": 1, "ext": "mp3"}, {"title": "Dance / Grind", "track": 2, "ext": "mp3"}]


def cached_release(artist="112", credit="112", title="Forever", date="2020-05-01",
                   discs=((("rec-1", "Intro"), ("rec-2", "Dance / Grind")),), special=0):
    """A cached MusicBrainz release as _fetch_mb_release_tracklist stores it."""
    tracks = [{"track": pos, "disc": d, "title": t, "mb_trackid": rec}
              for d, disc in enumerate(discs, 1) for pos, (rec, t) in enumerate(disc, 1)]
    media = [{"position": d, "format": "CD", "track_count": len(disc), "special_tracks": special}
             for d, disc in enumerate(discs, 1)]
    return {"ok": True, "tracks": tracks, "release_title": title, "date": date,
            "beets_release": {"artist": artist, "artist_credit": credit, "artist_id": ARTIST_ID, "media": media}}


def setUpModule():
    cfg = tempfile.mkdtemp()  # backend.app_runtime defaults BEETSDIR to /config
    patcher = mock.patch.dict(os.environ, {"BEETSDIR": cfg})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    unittest.addModuleCleanup(shutil.rmtree, cfg, True)


class _PluginCase(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.td, True)
        self.root = Path(self.td) / "music"
        self.root.mkdir()
        self.lib = Library(os.path.join(self.td, "lib.blb"), directory=str(self.root))
        self.addCleanup(lambda: self.lib._connection().close())
        sources = list(beets_config.sources)
        self.addCleanup(lambda: beets_config.sources.__setitem__(slice(None), sources))
        self.token = "e" * 64
        WebManagerPlugin()
        set_api_key(self.token)
        self.addCleanup(set_api_key, None)
        beets_web_app.config["lib"] = self.lib
        beets_web_app.config["TESTING"] = True
        self.client = beets_web_app.test_client()

    def post(self, body, token=None):
        return self.client.post("/webmanager/destination_preview", json=body,
                                headers={"Authorization": f"Bearer {token or self.token}"})

    def preview(self, album=ALBUM, tracks=TRACKS):
        res = self.post({"album": album, "items": tracks})
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        return res.get_json()

    def beets_destinations(self, album=ALBUM, tracks=TRACKS):
        """Add the album for real, then ask Beets where its items belong."""
        items = []
        for t in tracks:
            fields = {k: v for k, v in t.items() if k != "ext"}
            src = Path(self.td) / "src" / f"{t['track']}.{t['ext']}"
            src.parent.mkdir(exist_ok=True)
            src.write_bytes(b"x")
            items.append(Item(path=str(src).encode(), **album, **fields))
        self.lib.add_album(items)
        return [os.fsdecode(i.destination()) for i in items]


class DestinationPreviewOperationTests(_PluginCase):
    def test_beets_default_paths_match_beets_destination(self):
        res = self.preview()
        self.assertTrue(res["reliable"], res["reasons"])
        got = [r["destination"] for r in res["items"]]
        self.assertEqual(got, self.beets_destinations())
        # Beets' stock default: $albumartist/$album%aunique{}/$track $title
        self.assertEqual(Path(got[0]), self.root / "112" / "Forever" / "01 Intro.mp3")
        self.assertEqual(Path(got[1]).name, "02 Dance _ Grind.mp3")  # Beets' replacements

    def test_custom_default_path_matches_beets_destination(self):
        beets_config["paths"]["default"] = "$albumartist/[$year] $album {$mb_releasegroupid}/%left{$title,5} - $track"
        res = self.preview()
        self.assertTrue(res["reliable"], res["reasons"])
        self.assertEqual(res["path_query"], "default")
        got = [r["destination"] for r in res["items"]]
        self.assertEqual(got, self.beets_destinations())
        self.assertEqual(Path(got[0]).parent, self.root / "112" / f"[2020] Forever {{{RG}}}")

    def test_various_artists_release_uses_beets_comp_format(self):
        va = {**ALBUM, "albumartist": "Various Artists", "albumartist_credit": "Various Artists", "mb_albumartistid": VA_ID}
        res = self.preview(album=va)
        self.assertTrue(res["reliable"], res["reasons"])
        self.assertEqual(res["path_query"], "comp:true")
        self.assertEqual(Path(res["items"][0]["destination"]).parent, self.root / "Compilations" / "Forever")

    def test_credit_text_is_not_the_folder_beets_writes(self):
        # MusicBrainz credits the release "JAY-Z"; Beets writes the canonical
        # artist name "Jay-Z" unless its artist_credit option is on.
        res = self.preview(album=JAYZ)
        self.assertTrue(res["reliable"], res["reasons"])
        got = [r["destination"] for r in res["items"]]
        self.assertEqual(Path(got[0]).parent, self.root / "Jay-Z" / "The Blueprint")
        self.assertEqual(got, self.beets_destinations(album=JAYZ))

    def test_artist_credit_option_uses_the_credit_text(self):
        beets_config["artist_credit"] = True
        res = self.preview(album=JAYZ)
        self.assertTrue(res["reliable"], res["reasons"])
        self.assertEqual(Path(res["items"][0]["destination"]).parent, self.root / "JAY-Z" / "The Blueprint")
        self.assertEqual([r["destination"] for r in res["items"]],
                         self.beets_destinations(album={**JAYZ, "albumartist": "JAY-Z"}))

    def test_unknown_album_artist_is_not_reliable(self):
        res = self.preview(album={k: v for k, v in ALBUM.items() if k not in ("albumartist", "albumartist_credit")})
        self.assertFalse(res["reliable"])
        self.assertTrue(any("$albumartist" in r for r in res["reasons"]), res["reasons"])

    def test_localized_aliases_make_names_unknown(self):
        beets_config["import"]["languages"] = ["en"]
        res = self.preview()
        self.assertFalse(res["reliable"])
        self.assertTrue(any("$albumartist" in r for r in res["reasons"]), res["reasons"])

    def test_field_known_only_after_import_is_not_reliable(self):
        beets_config["paths"]["default"] = "$albumartist/$album ($label)/$track $title"
        res = self.preview()
        self.assertFalse(res["reliable"])
        self.assertTrue(any("$label" in r for r in res["reasons"]), res["reasons"])

    def test_query_on_unknown_field_is_not_reliable(self):
        beets_config["paths"]["albumtype:soundtrack"] = "Soundtracks/$album/$track $title"
        res = self.preview()
        self.assertFalse(res["reliable"])
        self.assertTrue(any("$albumtype" in r for r in res["reasons"]), res["reasons"])

    def test_plugin_template_function_is_not_reliable(self):
        beets_config["paths"]["default"] = "%bucket{$albumartist}/$album/$track $title"
        res = self.preview()
        self.assertFalse(res["reliable"])
        self.assertTrue(any("%bucket" in r for r in res["reasons"]), res["reasons"])

    def test_original_date_makes_year_unknown(self):
        beets_config["paths"]["default"] = "$albumartist/$album ($year)/$track $title"
        beets_config["original_date"] = True
        res = self.preview()
        self.assertFalse(res["reliable"])
        self.assertTrue(any("$year" in r for r in res["reasons"]), res["reasons"])

    def test_aunique_with_an_existing_twin_album_is_not_reliable(self):
        self.beets_destinations()  # the library now has 112 / Forever
        res = self.preview()
        self.assertFalse(res["reliable"])
        self.assertTrue(any("disambiguator" in r for r in res["reasons"]), res["reasons"])

    def test_preview_writes_nothing(self):
        self.preview()
        self.assertEqual(len(list(self.lib.items())), 0)
        self.assertEqual(len(list(self.lib.albums())), 0)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_bad_requests_are_refused_without_echo(self):
        for body in ({}, {"album": ALBUM}, {"album": ALBUM, "items": []},
                     {"album": ALBUM, "items": [{"title": "x", "track": 1, "ext": "../etc"}]},
                     {"album": ALBUM, "items": [{"title": "x", "track": "1; drop", "ext": "mp3"}]},
                     {"album": {**ALBUM, "year": "2020"}, "items": TRACKS}):
            res = self.post(body)
            self.assertEqual(res.status_code, 400, body)
            self.assertNotIn("drop", res.get_data(as_text=True))

    def test_requires_auth_and_is_advertised(self):
        self.assertEqual(self.post({"album": ALBUM, "items": TRACKS}, token="c" * 64).status_code, 401)
        status = self.client.get("/webmanager/status", headers={"Authorization": f"Bearer {self.token}"})
        self.assertIn("destination_preview", status.get_json()["capabilities"])


class _BackendCase(_PluginCase):
    """Web Manager side: adapter + _build_import_target_preview end to end."""

    def setUp(self):
        super().setUp()
        self.adapter = BeetsAdapter()
        self.adapter._request = self._request
        self.release = cached_release()
        self.src = Path(self.td) / "downloads" / "112 - Forever"
        self.src.mkdir(parents=True)
        self.files = [self.src / "01 intro.mp3", self.src / "02 dance.mp3"]
        for f in self.files:
            f.write_bytes(b"x")
        for p in (
            mock.patch.object(import_service, "beets_adapter", self.adapter),
            mock.patch.object(import_service, "_resolve_import_review_source_path", return_value=(self.src, None)),
            mock.patch.object(import_service, "_target_preview_source_files", return_value=self.files),
            mock.patch.object(import_service, "_cached_mb_release_tracklist", side_effect=lambda _rid: self.release),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _request(self, method, path, params=None, json_data=None, headers=None, timeout=None):
        q = ("?" + urllib.parse.urlencode(params)) if params else ""
        resp = self.client.open(path + q, method=method, json=json_data,
                                headers={"Authorization": f"Bearer {self.token}"})
        if resp.status_code == 404:
            raise BeetsAdapterNotFoundError("nf", status_code=404)
        if resp.status_code >= 400:
            raise BeetsAdapterError("err", status_code=resp.status_code)
        return resp.get_json()

    def payload(self):
        return {
            "path": str(self.src), "release_group_id": RG, "representative_release_id": REL,
            "artist": "112", "album": "Forever", "year": "2020", "identity_validated": True,
            "track_mapping": [
                {"num": 1, "status": "matched", "mb_title": "Intro", "local_title": "intro", "mb_trackid": "rec-1"},
                {"num": 2, "status": "matched", "mb_title": "Dance / Grind", "local_title": "dance", "mb_trackid": "rec-2"},
            ],
        }



class ImportTargetPreviewUsesBeetsTests(_BackendCase):
    def test_preview_is_the_folder_beets_writes(self):
        preview = import_service._build_import_target_preview(self.payload())
        self.assertEqual(preview["destination_source"], "beets")
        expected = self.beets_destinations()
        self.assertEqual([t["target_path"] for t in preview["tracks"]], [str(Path(p)) for p in expected])
        self.assertEqual(preview["album_path"], str(Path(expected[0]).parent))
        self.assertEqual(preview["album_folder"], "112/Forever")
        self.assertNotIn("(2020)", preview["album_path"])  # not Web Manager's old layout
        self.assertTrue(preview["safe"], preview["blocked_reasons"])

    def test_custom_paths_preview_is_the_folder_beets_writes(self):
        beets_config["paths"]["default"] = "$albumartist/$year - $album/$track. $title"
        preview = import_service._build_import_target_preview(self.payload())
        expected = self.beets_destinations()
        self.assertEqual([t["target_path"] for t in preview["tracks"]], [str(Path(p)) for p in expected])
        self.assertEqual(preview["album_folder"], "112/2020 - Forever")

    def test_jay_z_credit_previews_the_canonical_folder(self):
        self.release = cached_release(artist="Jay-Z", credit="JAY-Z", title="The Blueprint")
        payload = {**self.payload(), "artist": "JAY-Z", "album": "The Blueprint"}  # the match shows the credit
        preview = import_service._build_import_target_preview(payload)
        self.assertEqual(preview["destination_source"], "beets")
        self.assertEqual(preview["album_folder"], "Jay-Z/The Blueprint")
        expected = self.beets_destinations(album={**JAYZ})
        self.assertEqual([t["target_path"] for t in preview["tracks"]], [str(Path(p)) for p in expected])

    def test_release_not_cached_shows_no_path(self):
        self.release = None
        preview = import_service._build_import_target_preview(self.payload())
        self.assertEqual(preview["destination_source"], "unavailable")
        self.assertEqual(preview["album_path"], "")
        self.assertTrue(any("$albumartist" in w for w in preview["warnings"]), preview["warnings"])

    def test_unreliable_destination_shows_no_path_and_says_why(self):
        beets_config["paths"]["default"] = "$albumartist/$album ($label)/$track $title"
        preview = import_service._build_import_target_preview(self.payload())
        self.assertEqual(preview["destination_source"], "unavailable")
        self.assertEqual(preview["album_path"], "")
        self.assertEqual(preview["album_folder"], "")
        self.assertTrue(all(t["target_path"] == "" for t in preview["tracks"]))
        self.assertTrue(any("$label" in w for w in preview["warnings"]), preview["warnings"])
        self.assertEqual(preview["tracks_to_import_count"], 2)
        self.assertTrue(preview["safe"], preview["blocked_reasons"])

    def test_beets_unavailable_shows_no_path(self):
        def down(*_a, **_k):
            raise BeetsAdapterError("down", status_code=503)
        self.adapter._request = down
        preview = import_service._build_import_target_preview(self.payload())
        self.assertEqual(preview["destination_source"], "unavailable")
        self.assertEqual(preview["album_path"], "")
        self.assertTrue(any("not available" in w for w in preview["warnings"]), preview["warnings"])

    def test_destination_outside_the_library_is_never_shown(self):
        outside = str(Path(self.td) / "elsewhere" / "x.mp3")
        with mock.patch.object(self.adapter, "preview_destinations", return_value={
                "reliable": True, "reasons": [], "library_directory": str(self.root),
                "items": [{"destination": outside}, {"destination": outside}]}):
            preview = import_service._build_import_target_preview(self.payload())
        self.assertEqual(preview["destination_source"], "unavailable")
        self.assertEqual(preview["album_path"], "")
        self.assertTrue(any("outside its library directory" in w for w in preview["warnings"]), preview["warnings"])

    def test_folder_already_in_place_is_not_a_conflict(self):
        dest = self.root / "112" / "Forever"
        dest.mkdir(parents=True)
        files = [dest / "01 Intro.mp3", dest / "02 Dance _ Grind.mp3"]
        for f in files:
            f.write_bytes(b"x")
        with mock.patch.object(import_service, "_resolve_import_review_source_path", return_value=(dest, None)), \
                mock.patch.object(import_service, "_target_preview_source_files", return_value=files):
            preview = import_service._build_import_target_preview({**self.payload(), "path": str(dest)})
        self.assertTrue(preview["target_folder_exists"])
        self.assertFalse(preview["target_folder_conflict"])
        self.assertEqual(preview["already_imported_count"], 2)

    def test_existing_target_folder_still_blocks(self):
        (self.root / "112" / "Forever").mkdir(parents=True)
        preview = import_service._build_import_target_preview(self.payload())
        self.assertTrue(preview["target_folder_exists"])
        self.assertIn("target album folder already exists", preview["blocked_reasons"])



class AutoImportNeedsBeetsDestinationTests(_BackendCase):
    """Unattended imports (auto-enqueue, reconcile, Import All) go through
    evaluate_import_eligibility; with no Beets-computed folder the existing-
    folder check cannot run, so they must wait for a manual confirmation."""

    REASON = "Beets could not compute the target folder; confirm this import manually"

    def eligibility(self):
        import_service._IMPORT_TARGET_PREVIEW_CACHE.clear()
        payload = {**self.payload(), "mb_albumid": REL, "mb_releasegroupid": RG, "confidence_score": 0.95,
                   "selected_match": {"preflight_status": "passed", "is_importable": True, "identity_validated": True}}
        with mock.patch.object(import_service, "_pending_review_is_quality_upgrade", return_value=False), \
                mock.patch.object(import_service, "_import_review_selected_source_files", return_value=self.files):
            return import_service.evaluate_import_eligibility(payload)

    def test_beets_computed_new_folder_stays_eligible(self):
        result = self.eligibility()
        self.assertEqual(result["target_preview"]["destination_source"], "beets")
        self.assertFalse(result["target_preview"]["target_folder_exists"])
        self.assertTrue(result["eligible"], result["blocking_reasons"])

    def test_unreliable_destination_is_not_auto_imported(self):
        with mock.patch.object(self.adapter, "preview_destinations", return_value={
                "reliable": False, "reasons": ["Beets' path format uses $label"], "items": [{}, {}]}):
            result = self.eligibility()
        self.assertFalse(result["eligible"])
        self.assertIn(self.REASON, result["blocking_reasons"])
        self.assertTrue(result["target_preview"]["safe"])  # manual Import with ID is unchanged
        self.assertNotIn(self.REASON, result["target_preview"]["blocked_reasons"])

    def test_beets_unavailable_is_not_auto_imported(self):
        from backend.beets_adapter import BeetsUnavailableError
        with mock.patch.object(self.adapter, "preview_destinations", side_effect=BeetsUnavailableError("down")):
            result = self.eligibility()
        self.assertFalse(result["eligible"])
        self.assertIn(self.REASON, result["blocking_reasons"])
        self.assertTrue(result["target_preview"]["safe"])


class BeetsReleaseArtistTests(unittest.TestCase):
    """The release artist strings, built as Beets' MusicBrainz source does."""

    def test_canonical_and_credit_names_with_joinphrases(self):
        from backend.matching_service import _beets_release_artist
        credits = [
            {"name": "JAY-Z", "joinphrase": " & ", "artist": {"id": ARTIST_ID.upper(), "name": "Jay-Z"}},
            {"name": "Kanye West", "joinphrase": "", "artist": {"id": "x", "name": "Ye"}},
        ]
        self.assertEqual(_beets_release_artist(credits),
                         {"artist": "Jay-Z & Ye", "artist_credit": "JAY-Z & Kanye West", "artist_id": ARTIST_ID})

    def test_cache_only_read_never_fetches(self):
        import backend.matching_service as ms
        with mock.patch.object(ms, "_mb_release_tracklist_read_disk", return_value=None), \
                mock.patch("backend.provider_boundary.call_with_retry", side_effect=AssertionError("network")):
            self.assertIsNone(ms._cached_mb_release_tracklist("33333333-3333-4333-8333-333333333333"))


class MultiDiscNumberingTests(_BackendCase):
    """QA #906 B1: Beets numbers tracks by release-wide index (TrackInfo.index)
    unless per_disc_numbering is on; "num" in the mapping is the position on
    the disc. Disc 1 #1 "Intro" + disc 2 #1 "Outro"."""

    def setUp(self):
        super().setUp()
        self.release = cached_release(discs=((("rec-1", "Intro"),), (("rec-2", "Outro"),)))

    def payload(self):
        p = super().payload()
        p["track_mapping"] = [{"num": 1, "status": "matched", "mb_title": "Intro", "mb_trackid": "rec-1"},
                              {"num": 1, "status": "matched", "mb_title": "Outro", "mb_trackid": "rec-2"}]
        return p

    def _beets_track(self, per_disc):
        from beets.autotag.hooks import TrackInfo
        beets_config["per_disc_numbering"] = per_disc
        return TrackInfo(title="Outro", track_id="x", index=2, medium=2, medium_index=1, medium_total=1).item_data["track"]

    def test_disc2_track_number_matches_what_beets_writes(self):
        beets_track = self._beets_track(False)
        preview = import_service._build_import_target_preview(self.payload())
        self.assertEqual(preview["destination_source"], "beets", preview["warnings"])
        self.assertEqual(beets_track, 2)
        self.assertEqual(Path(preview["tracks"][1]["target_path"]).name, "02 Outro.mp3")

    def test_per_disc_numbering_uses_the_position_on_the_disc(self):
        beets_track = self._beets_track(True)
        beets_config["paths"]["default"] = "$albumartist/$album/$disc-$track $title"
        preview = import_service._build_import_target_preview(self.payload())
        self.assertEqual(preview["destination_source"], "beets", preview["warnings"])  # N2: known, so reliable
        self.assertEqual(Path(preview["tracks"][1]["target_path"]).name, f"02-{beets_track:02d} Outro.mp3")

    def test_recording_not_on_the_cached_release_is_not_reliable(self):
        p = self.payload()
        p["track_mapping"][1]["mb_trackid"] = "rec-elsewhere"
        preview = import_service._build_import_target_preview(p)
        self.assertEqual(preview["destination_source"], "unavailable")
        self.assertTrue(any("$track" in w for w in preview["warnings"]), preview["warnings"])

    def test_pregap_data_or_video_tracks_are_not_reliable(self):
        self.release = cached_release(discs=((("rec-1", "Intro"),), (("rec-2", "Outro"),)), special=1)
        preview = import_service._build_import_target_preview(self.payload())
        self.assertEqual(preview["destination_source"], "unavailable")

    def test_ignored_media_is_not_reliable(self):
        beets_config["match"]["ignored_media"] = ["CD"]
        preview = import_service._build_import_target_preview(self.payload())
        self.assertEqual(preview["destination_source"], "unavailable")


class DestinationPreviewWorkTests(_PluginCase):
    """Security review N2/N3 of #906: no template evaluation for an
    unreliable preview; queries and the %aunique twin lookup once per request."""

    TRACKS3 = [{"title": f"T{i}", "track": i, "ext": "mp3"} for i in (1, 2, 3)]

    def test_unreliable_preview_does_not_evaluate_destinations(self):
        beets_config["original_date"] = True
        beets_config["paths"]["default"] = "$albumartist/$album ($year)/$track $title"
        with mock.patch.object(Item, "destination", autospec=True, side_effect=Item.destination) as dest:
            res = self.preview(tracks=self.TRACKS3)
        self.assertFalse(res["reliable"])
        self.assertEqual(dest.call_count, 0)
        self.assertEqual(res["items"], [{"destination": ""}] * 3)

    def test_queries_and_twin_lookup_run_once_per_request(self):
        import beetsplug.webmanager.read_ops as ro
        beets_config["paths"] = {"comp:true": "C/$album/$track", "albumartist:Nobody": "S/$album/$track",
                                 "default": "%aunique{}$albumartist/$album/$track $title"}
        with mock.patch.object(ro, "parse_query_string", side_effect=ro.parse_query_string) as pqs, \
                mock.patch.object(type(self.lib), "albums", autospec=True, side_effect=type(self.lib).albums) as albums, \
                mock.patch.object(Item, "destination", autospec=True, side_effect=Item.destination) as dest:
            res = self.preview(tracks=self.TRACKS3)
        self.assertTrue(res["reliable"], res["reasons"])
        from beets.util.pathformats import PF_KEY_DEFAULT
        n_queries = sum(1 for q, _f in self.lib.path_formats if q != PF_KEY_DEFAULT)
        self.assertGreaterEqual(n_queries, 2)
        self.assertEqual(pqs.call_count, n_queries)  # not n_queries per item
        self.assertEqual(albums.call_count, 1)
        self.assertEqual(dest.call_count, 3)
        self.assertEqual(res["items"], [{"destination": d} for d in self.beets_destinations(tracks=self.TRACKS3)])


class ImportOptionTests(_PluginCase):
    """QA #906 F1/N8: Beets import options that rewrite path fields."""

    def test_set_fields_makes_its_fields_unknown(self):
        beets_config["import"]["set_fields"] = {"albumartist": "Someone Else"}
        res = self.preview()
        self.assertFalse(res["reliable"])
        self.assertTrue(any("$albumartist" in r for r in res["reasons"]), res["reasons"])

    def test_preferred_countries_make_year_unknown(self):
        beets_config["match"]["preferred"]["countries"] = ["US"]
        beets_config["paths"]["default"] = "$albumartist/$album ($year)/$track $title"
        res = self.preview()
        self.assertFalse(res["reliable"])
        self.assertTrue(any("$year" in r for r in res["reasons"]), res["reasons"])


class ImportTimePluginTests(_PluginCase):
    """QA #906 B2: a loaded plugin that rewrites a path field at import."""

    def plugins(self, *names):
        import beetsplug.webmanager.operations as ops_mod
        p = mock.patch.object(ops_mod, "get_loaded_plugin_names", return_value=["webmanager", *names])
        p.start()
        self.addCleanup(p.stop)

    def test_ftintitle_makes_title_unknown(self):
        self.plugins("ftintitle")
        res = self.preview()
        self.assertFalse(res["reliable"])
        self.assertTrue(any("ftintitle" in r and "$title" in r for r in res["reasons"]), res["reasons"])

    def test_ftintitle_without_title_in_the_format_is_reliable(self):
        self.plugins("ftintitle")
        beets_config["paths"]["default"] = "$albumartist/$album/$track"
        self.assertTrue(self.preview()["reliable"])

    def test_unknown_plugin_is_not_reliable(self):
        self.plugins("somethingnew")
        res = self.preview()
        self.assertFalse(res["reliable"])
        self.assertTrue(any("somethingnew" in r for r in res["reasons"]), res["reasons"])

    def test_plugins_that_do_not_rewrite_path_fields_stay_reliable(self):
        self.plugins("fetchart", "embedart", "lastgenre", "chroma", "scrub", "zero", "musicbrainz")
        res = self.preview()
        self.assertTrue(res["reliable"], res["reasons"])

    def test_zero_with_update_database_counts_its_fields(self):
        self.plugins("zero")
        beets_config["zero"]["update_database"] = True
        beets_config["zero"]["fields"] = ["title"]
        res = self.preview()
        self.assertFalse(res["reliable"])
        self.assertTrue(any("zero" in r for r in res["reasons"]), res["reasons"])


if __name__ == "__main__":
    unittest.main()
