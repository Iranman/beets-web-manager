"""ADR 0008: the ``$canonical_artist`` Beets path field, the import hold and
the config.yaml migration. Real Beets Library and importer, temp dirs, no network."""
import os
import shutil
import struct
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

import mutagen.id3
import mutagen.wave
from beets import config as beets_config
from beets import plugins as beets_plugins
from beets.library import Album, Item, Library

import backend.canonical_artist as ca
import backend.provider_boundary as provider_boundary
from backend import beets_embedded
from backend.matching_service import import_refusal_reason_code
from beetsplug.web import app as beets_web_app
from beetsplug.webmanager import WebManagerPlugin, canonical_path
from beetsplug.webmanager.auth import set_api_key
import beetsplug.webmanager.operations as ops_mod

TOKEN = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
CHAINZ = "dff0d392-4cd5-4052-9fbb-f485df3891e5"
DRAKE = "9fff2f8a-21e6-47de-a2b8-7f449929d43f"
BACH = "24f1766e-9635-4d58-a4d4-9413f9f98a4c"
HEWITT = "0bd7dc55-2c3b-4a43-a9ea-2bc4b1e9a1a4"
RG = "4b9a2a7d-5b9c-4d6b-9d9f-0f3c2a4e1d11"
ROOT = Path(__file__).resolve().parents[1]


def _shipped_paths():
    import yaml
    return yaml.safe_load((ROOT / "config.yaml.example").read_text(encoding="utf-8"))["paths"]


class _Base(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.td, True)
        self.music = os.path.join(self.td, "music")
        os.makedirs(self.music)
        self.cache = ca.ArtistNameCache(Path(self.td) / ca.CACHE_FILENAME)
        p = mock.patch.object(ca, "_default_cache", self.cache)
        p.start()
        self.addCleanup(p.stop)
        self._set_paths(_shipped_paths())
        for name, fn in (("item_field_getters", canonical_path.item_field),
                         ("album_field_getters", canonical_path.album_field)):
            g = mock.patch.object(beets_plugins, name, return_value={canonical_path.FIELD: fn})
            g.start()
            self.addCleanup(g.stop)
        self.lib = Library(os.path.join(self.td, "lib.blb"), directory=self.music)
        self.addCleanup(lambda: self.lib._connection().close())

    def _set_paths(self, paths):
        """An overlay that is removed again: confuse layers `paths:`, so
        set() on restore would leave this test's keys behind for other tests."""
        beets_config["paths"].get()  # resolve the lazy config, so set() adds sources[0]
        beets_config["paths"].set(paths)
        source = beets_config.sources[0]
        self.addCleanup(lambda: beets_config.sources.remove(source))

    def _album(self, albumartist, ids, title="Based on a T.R.U. Story"):
        item = Item(path=os.fsencode(os.path.join(self.td, "src.mp3")), title="No Lie", artist=albumartist,
                    albumartist=albumartist, album=title, year=2012, track=1, mb_releasegroupid=RG,
                    mb_albumartistid=ids[0] if ids else "", mb_albumartistids=ids)
        return self.lib.add_album([item]), item

    def _dest(self, item):
        return os.path.relpath(os.fsdecode(item.destination()), self.music).replace(os.sep, "/")


class FieldTests(_Base):
    def test_feat_credit_lands_in_first_artist_canonical_folder(self):
        self.cache.put(CHAINZ, "2 Chainz")
        album, item = self._album("2 Chainz feat. Drake", [CHAINZ, DRAKE])
        self.assertEqual(self._dest(item).split("/")[:2],
                         [f"2 Chainz ({CHAINZ})", f"Based on a T.R.U. Story (2012) {{{RG}}}"])
        self.assertEqual(album.evaluate_template("$canonical_artist"), f"2 Chainz ({CHAINZ})")
        self.assertNotIn("feat", self._dest(item).split("/")[0])

    def test_composer_first_credit_goes_to_composer_folder(self):
        self.cache.put(BACH, "Johann Sebastian Bach")
        _album, item = self._album("Johann Sebastian Bach; Angela Hewitt", [BACH, HEWITT], "Goldberg Variations")
        self.assertEqual(self._dest(item).split("/")[0], f"Johann Sebastian Bach ({BACH})")

    def test_singleton_uses_first_track_artist(self):
        self.cache.put(CHAINZ, "2 Chainz")
        item = Item(path=b"/x.mp3", title="T", artist="2 Chainz & Lil Wayne", album="",
                    mb_artistid=CHAINZ, mb_artistids=[CHAINZ])
        self.lib.add(item)
        self.assertEqual(canonical_path.item_field(item), f"2 Chainz ({CHAINZ})")

    def test_unresolved_never_produces_a_credit_folder(self):
        _album, item = self._album("2 Chainz feat. Drake", [CHAINZ, DRAKE])  # not cached
        with mock.patch.object(ca, "_fetch_artist") as fetch:
            with self.assertRaises(canonical_path.CanonicalArtistUnresolved) as cm:
                item.destination()
            fetch.assert_not_called()  # the field never asks MusicBrainz
        self.assertEqual(cm.exception.reason, "not_cached")
        _album2, bare = self._album("2 Chainz feat. Drake", [])
        with self.assertRaises(canonical_path.CanonicalArtistUnresolved) as cm:
            bare.destination()
        self.assertEqual(cm.exception.reason, ca.MISSING_MBID)

    def test_live_path_settings_are_passed(self):
        self.cache.put(CHAINZ, "2 Chainz")
        _album, item = self._album("2 Chainz", [CHAINZ])
        with mock.patch.object(ca, "resolve", wraps=ca.resolve) as spy:
            item.destination()
        kw = spy.call_args.kwargs
        self.assertEqual(set(kw) >= {"replacements", "asciify", "max_length", "sep_replace"}, True)
        self.assertEqual(kw["max_length"], __import__("beets.util", fromlist=["x"]).get_max_filename_length())

    def test_already_canonical_album_is_not_moved(self):
        self.cache.put(CHAINZ, "2 Chainz")
        _album, item = self._album("2 Chainz feat. Drake", [CHAINZ, DRAKE])
        dest = os.fsdecode(item.destination())
        os.makedirs(os.path.dirname(dest))
        Path(dest).write_bytes(b"x")
        item.path = os.fsencode(dest)
        item.store()
        item.move()
        self.assertEqual(os.fsdecode(item.path), dest)
        self.assertEqual(len(os.listdir(self.music)), 1)


def _wav(folder, artist, album, albumartist_id=""):
    os.makedirs(folder)
    path = os.path.join(folder, "01.wav")
    with wave.open(path, "w") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(struct.pack("<h", 0) * 800)
    mw = mutagen.wave.WAVE(path)
    mw.add_tags()
    for frame in (mutagen.id3.TIT2(encoding=3, text=["Track 1"]), mutagen.id3.TPE1(encoding=3, text=[artist]),
                  mutagen.id3.TPE2(encoding=3, text=[artist]), mutagen.id3.TALB(encoding=3, text=[album]),
                  mutagen.id3.TRCK(encoding=3, text=["1"]), mutagen.id3.TDRC(encoding=3, text=["2012"])):
        mw.tags.add(frame)
    if albumartist_id:
        mw.tags.add(mutagen.id3.TXXX(encoding=3, desc="MusicBrainz Album Artist Id", text=[albumartist_id]))
    mw.save()


class ImportHoldTests(_Base):
    def setUp(self):
        super().setUp()
        self.downloads = os.path.join(self.td, "downloads")
        os.makedirs(self.downloads)
        self._dir = beets_config["directory"].get()
        beets_config["directory"] = self.music
        self.addCleanup(lambda: beets_config["directory"].set(self._dir))
        WebManagerPlugin()
        set_api_key(TOKEN)
        ops_mod.set_allowed_roots([self.music, self.downloads])
        ops_mod.set_import_roots([self.downloads])
        self.addCleanup(set_api_key, None)
        self.addCleanup(ops_mod.set_allowed_roots, None)
        self.addCleanup(ops_mod.set_import_roots, None)
        beets_web_app.config["lib"] = self.lib
        beets_web_app.config["TESTING"] = True
        self.client = beets_web_app.test_client()

    def _post(self, path, **body):
        return self.client.post(path, headers={"Authorization": f"Bearer {TOKEN}"}, json=body)

    def _music_files(self):
        return [os.path.relpath(os.path.join(d, f), self.music).replace(os.sep, "/")
                for d, _s, fs in os.walk(self.music) for f in fs]

    def test_missing_mbid_is_held_for_review_and_nothing_is_placed(self):
        src = os.path.join(self.downloads, "2 Chainz feat. Drake - Album")
        _wav(src, "2 Chainz feat. Drake", "Album")
        body = self._post("/webmanager/import", paths=[src]).get_json()
        row = body["skipped"][0]
        self.assertEqual((row["reason"], row["reason_detail"]), ("canonical_artist_unresolved", ca.MISSING_MBID))
        self.assertEqual(self._music_files(), [])
        self.assertEqual(len(list(self.lib.albums())), 0)

    def test_provider_outage_is_held_retryable(self):
        src = os.path.join(self.downloads, "A")
        _wav(src, "2 Chainz feat. Drake", "Album", CHAINZ)
        err = provider_boundary.ProviderError(provider_boundary.ProviderOutcome.TRANSIENT_ERROR, "down")
        with mock.patch.object(ca, "_fetch_artist", side_effect=err):
            row = self._post("/webmanager/import", paths=[src]).get_json()["skipped"][0]
        self.assertEqual(row["reason_detail"], ca.PROVIDER_UNAVAILABLE)
        self.assertTrue(row["canonical_artist"]["retryable"])
        self.assertEqual(self._music_files(), [])

    def test_cache_miss_resolved_before_the_move_lands_in_canonical_folder(self):
        src = os.path.join(self.downloads, "B")
        _wav(src, "2 Chainz feat. Drake", "Album", CHAINZ)
        with mock.patch.object(ca, "_fetch_artist", return_value={"id": CHAINZ, "name": "2 Chainz"}) as fetch:
            body = self._post("/webmanager/import", paths=[src]).get_json()
        self.assertEqual(body["skipped"], [])
        self.assertEqual(fetch.call_count, 1)  # once per album, not per item
        self.assertEqual({f.split("/")[0] for f in self._music_files()}, {f"2 Chainz ({CHAINZ})"})

    def _use_starter_paths(self):
        import yaml
        body = beets_embedded._STARTER_CONFIG_TEMPLATE.format(directory_line=f"directory: {self.music}",
                                                              library_line="library: lib.blb")
        self._set_paths(yaml.safe_load(body)["paths"])

    def test_fresh_install_starter_config_places_verified_and_holds_unverified(self):
        # The fresh-install starter config itself (not config.yaml.example).
        self._use_starter_paths()
        good, bare = os.path.join(self.downloads, "good"), os.path.join(self.downloads, "bare")
        _wav(good, "2 Chainz feat. Drake", "Album", CHAINZ)
        _wav(bare, "Nobody Known", "Other Album")
        with mock.patch.object(ca, "_fetch_artist", return_value={"id": CHAINZ, "name": "2 Chainz"}):
            body = self._post("/webmanager/import", paths=[good, bare]).get_json()
        self.assertEqual([(r["reason"], r["reason_detail"]) for r in body["skipped"]],
                         [("canonical_artist_unresolved", ca.MISSING_MBID)])
        self.assertEqual({f.split("/")[0] for f in self._music_files()}, {f"2 Chainz ({CHAINZ})"})
        self.assertTrue(os.path.isfile(os.path.join(bare, "01.wav")))  # left in place for Review

    def test_unwritable_name_cache_holds_instead_of_crashing(self):
        src = os.path.join(self.downloads, "W")
        _wav(src, "2 Chainz", "Album", CHAINZ)
        with mock.patch.object(ca, "_fetch_artist", return_value={"id": CHAINZ, "name": "2 Chainz"}), \
                mock.patch.object(self.cache, "put", side_effect=PermissionError("/web-manager-data")):
            res = self._post("/webmanager/import", paths=[src])
        self.assertEqual(res.status_code, 200)
        row = res.get_json()["skipped"][0]
        self.assertEqual(row["reason_detail"], canonical_path.RESOLVER_UNAVAILABLE)
        self.assertEqual(self._music_files(), [])

    def test_destination_preview_reports_an_unresolved_artist(self):
        res = self._post("/webmanager/destination_preview",
                         album={"album": "Album", "albumartist": "Nobody", "mb_albumartistid": "", "year": 2012},
                         items=[{"title": "T", "track": 1, "ext": "mp3"}])
        self.assertEqual(res.status_code, 200, res.get_json())
        data = res.get_json()
        self.assertFalse(data["reliable"])
        self.assertTrue(any("$canonical_artist" in r for r in data["reasons"]), data["reasons"])

    def test_replace_item_file_refuses_an_unresolved_album(self):
        album, target = self._album("Nobody", [])
        for name, item in (("t.mp3", target), ("s.flac", None)):
            path = os.path.join(self.music, name)
            Path(path).write_bytes(b"x")
            if item is not None:
                item.path = os.fsencode(path)
                item.store()
        source = Item(path=os.fsencode(os.path.join(self.music, "s.flac")), title="No Lie")
        self.lib.add(source)
        res = self._post("/webmanager/replace-item-file", target_item_id=target.id, source_item_id=source.id)
        self.assertEqual((res.status_code, res.get_json()["error_code"]), (409, canonical_path.REFUSAL_CODE))
        self.assertTrue(os.path.isfile(os.path.join(self.music, "t.mp3")))

    def test_custom_template_without_the_field_is_not_held(self):
        # confuse layers `paths:`, so every shipped key is overridden
        self._set_paths({k: "$albumartist/$album/$title" for k in _shipped_paths()})
        src = os.path.join(self.downloads, "C")
        _wav(src, "Some Artist", "Album")
        body = self._post("/webmanager/import", paths=[src]).get_json()
        self.assertEqual(body["skipped"], [])
        self.assertEqual({f.split("/")[0] for f in self._music_files()}, {"Some Artist"})

    def test_move_refuses_an_unresolved_album(self):
        _album, item = self._album("2 Chainz feat. Drake", [])
        res = self._post("/webmanager/move", album_ids=[_album.id])
        self.assertEqual((res.status_code, res.get_json()["error_code"]), (409, canonical_path.REFUSAL_CODE))

    def test_refusal_code_reaches_acquisition(self):
        msg = ("The album's artist folder could not be verified from its MusicBrainz artist ID "
               "(missing_mbid) [reason_code=beets_canonical_artist_unresolved].")
        self.assertEqual(import_refusal_reason_code(msg), "beets_canonical_artist_unresolved")


OLD = beets_embedded.LEGACY_ARTIST_COMPONENT
CONFIG = (
    "# my beets\r\n"
    "directory: /music\r\n"
    "paths:\r\n"
    f'    default: "{OLD}/$album (%left{{$year,4}})/$title"   # keep me\r\n'
    f"    comp: '{OLD}/Comps/$title'\r\n"
    "    albumtype:soundtrack: Soundtracks/$album/$title\r\n"
    '    singleton: "$albumartist [x]/$title"\r\n'
    "plugins: web webmanager\r\n"
    "lastgenre:\r\n"
    f'    note: "{OLD}/not a path"\r\n'
)


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.td, True)
        self.cfg = os.path.join(self.td, "config.yaml")
        self.state = os.path.join(self.td, "data")
        os.makedirs(self.state)
        with open(self.cfg, "w", encoding="utf-8", newline="") as fh:
            fh.write(CONFIG)

    def _text(self):
        with open(self.cfg, encoding="utf-8", newline="") as fh:
            return fh.read()

    def test_rewrites_only_the_exact_shipped_component(self):
        rep = beets_embedded.migrate_artist_path_template(self.cfg, self.state)
        self.assertEqual(rep["rewritten"], ["default", "comp"])
        self.assertEqual(self._text(), CONFIG.replace(f'default: "{OLD}/', 'default: "$canonical_artist/')
                         .replace(f"comp: '{OLD}/", "comp: '$canonical_artist/"))
        backup = os.path.join(self.td, rep["backup"])
        self.assertTrue(rep["backup"].startswith("config.yaml.bak-canonical-artist-"))
        with open(backup, encoding="utf-8", newline="") as fh:
            self.assertEqual(fh.read(), CONFIG)
        self.assertTrue(os.path.isfile(os.path.join(self.state, beets_embedded.PATH_MIGRATION_STATE)))

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_symlinked_config_is_never_written(self):
        link = os.path.join(self.td, "linked.yaml")
        os.symlink(self.cfg, link)
        rep = beets_embedded.migrate_artist_path_template(link, self.state)
        self.assertEqual((rep["rewritten"], rep.get("skipped")), ([], "symlink"))
        self.assertEqual(self._text(), CONFIG)
        self.assertFalse(os.path.exists(os.path.join(self.state, beets_embedded.PATH_MIGRATION_STATE)))

    def test_chmod_failure_still_records_the_rewrite(self):
        real_chmod = os.chmod

        def chmod(path, *a, **kw):
            if os.fspath(path) == self.cfg:
                raise PermissionError(path)
            return real_chmod(path, *a, **kw)

        with mock.patch.object(beets_embedded.os, "chmod", chmod):
            rep = beets_embedded.migrate_artist_path_template(self.cfg, self.state)
        self.assertEqual(rep["rewritten"], ["default", "comp"])
        self.assertTrue(rep["ran"])
        self.assertTrue(os.path.isfile(os.path.join(self.state, beets_embedded.PATH_MIGRATION_STATE)))

    def test_idempotent_and_recorded(self):
        beets_embedded.migrate_artist_path_template(self.cfg, self.state)
        once = self._text()
        with open(self.cfg, "w", encoding="utf-8", newline="") as fh:  # the user sets it back
            fh.write(CONFIG)
        again = beets_embedded.migrate_artist_path_template(self.cfg, self.state)
        self.assertFalse(again["ran"])
        self.assertEqual(self._text(), CONFIG)
        os.remove(os.path.join(self.state, beets_embedded.PATH_MIGRATION_STATE))
        with open(self.cfg, "w", encoding="utf-8", newline="") as fh:
            fh.write(once)
        third = beets_embedded.migrate_artist_path_template(self.cfg, self.state)
        self.assertEqual((third["rewritten"], self._text()), ([], once))
        self.assertEqual(len([n for n in os.listdir(self.td) if ".bak-" in n]), 1)

    def test_custom_template_untouched_and_named(self):
        custom = 'paths:\n    default: "$albumartist/$album/$title"\n'
        with open(self.cfg, "w", encoding="utf-8", newline="") as fh:
            fh.write(custom)
        rep = beets_embedded.migrate_artist_path_template(self.cfg, self.state)
        self.assertEqual((rep["rewritten"], rep["backup"], self._text()), ([], "", custom))
        self.assertEqual(beets_embedded.legacy_artist_path_formats(
            [("default", "$albumartist/$album"), ("singleton", "Non-Album/$artist/$title"),
             ("comp", "$canonical_artist/$album")]), ["default"])

    def test_missing_config_is_not_recorded(self):
        os.remove(self.cfg)
        self.assertFalse(beets_embedded.migrate_artist_path_template(self.cfg, self.state)["ran"])
        self.assertEqual(os.listdir(self.state), [])

    def test_shipped_template_migrates_to_shipped_default(self):
        import yaml
        old = "paths:\n" + "".join(
            f'    {k}: "{v.replace("$canonical_artist", OLD, 1)}"\n' for k, v in _shipped_paths().items()
            if v.startswith("$canonical_artist/"))
        with open(self.cfg, "w", encoding="utf-8", newline="") as fh:
            fh.write(old)
        beets_embedded.migrate_artist_path_template(self.cfg, self.state)
        migrated = yaml.safe_load(self._text())["paths"]
        self.assertEqual(migrated, {k: v for k, v in _shipped_paths().items() if k in migrated})


class PublicSetupStatusTests(unittest.TestCase):
    def test_path_formats_stay_out_of_the_public_setup_report(self):
        import routes_setup
        report = routes_setup._plugin_library_report({"path_formats": [["default", "$x"]]})
        self.assertNotIn("path_formats", report)


class NoDataDirTests(unittest.TestCase):
    def test_unset_data_dir_holds_and_refuses_instead_of_crashing(self):
        obj = {"mb_albumartistid": CHAINZ, "albumartist": "2 Chainz"}
        with mock.patch.dict(os.environ), mock.patch.object(ca, "_default_cache", None), \
                mock.patch.object(ca, "_fetch_artist") as fetch:
            os.environ.pop("WEB_MANAGER_DATA_DIR", None)
            held = canonical_path.hold_reason(obj, singleton=False)
            with self.assertRaises(canonical_path.CanonicalArtistUnresolved) as raised:
                canonical_path.folder_for(mock.Mock(get=obj.get, _db=None), False)
        fetch.assert_not_called()
        self.assertEqual(held["reason"], canonical_path.RESOLVER_UNAVAILABLE)
        self.assertEqual(raised.exception.reason, canonical_path.RESOLVER_UNAVAILABLE)


class StarterConfigTests(unittest.TestCase):
    def test_fresh_install_starter_uses_the_shipped_canonical_paths(self):
        import yaml
        body = beets_embedded._STARTER_CONFIG_TEMPLATE.format(directory_line="directory: /music",
                                                              library_line="library: /config/l.blb")
        starter = yaml.safe_load(body)["paths"]
        shipped = _shipped_paths()
        self.assertEqual(starter, {k: shipped[k] for k in ("default", "singleton", "comp", "albumtype_single")})
        self.assertEqual(beets_embedded.legacy_artist_path_formats(list(starter.items())), [])
        self.assertEqual(beets_embedded._rewrite_paths_block(body), (body, []))


if __name__ == "__main__":
    unittest.main()
