"""Clean All artist-folder consolidation (backend/artist_consolidation.py)
against a real Beets library, real files and the real webmanager plugin.

Lidarr, Plex, MusicBrainz and AcoustID are fakes at their module boundary;
every filesystem and Beets change goes through the plugin exactly as in
production. The apply/rollback tests need pinned directory descriptors
(Linux, like CI); the planning tests run everywhere.
"""

import hashlib
import os
import shutil
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from beets import config as beets_config
from beets.library import Item, Library
from beetsplug.web import app as beets_web_app
from mediafile import MediaFile

import backend.app_runtime as app_runtime
import backend.artist_consolidation as ac
import backend.canonical_artist as canonical_artist
import backend.transaction_recovery as recovery
import beetsplug.webmanager.operations as ops_mod
from backend import resource_locks
from backend.beets_adapter import BeetsAdapter, BeetsAdapterError
from backend.transaction_engine import TransactionStore
from beetsplug.webmanager import WebManagerPlugin, pinned_fs
from beetsplug.webmanager.auth import set_api_key
from beetsplug.webmanager.engine_common import set_quarantine_root

TOKEN = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
if not getattr(beets_config, "_materialized", True):
    beets_config.read(user=False, defaults=True)  # Beets' defaults when this module runs alone
needs_pinned_fs = unittest.skipUnless(pinned_fs.supported(), "needs dir_fd (Linux, the supported platform)")

CHAINZ = "dff0d392-4cd5-4052-9fbb-f485df3891e5"
WAYNE = "ac9a487a-d9d2-4f27-bb23-0f4686488345"
BACH = "24f1766e-9635-4d58-a4d4-9413f9f98a4c"
GOULD = "4b13a0c5-ae45-4bda-9b1b-0a36aa96d7d2"
MARLEY = "ed2ac1e9-d51d-4eff-a2c2-85e81abd6360"
WAILERS = "c296e10c-110a-4103-9e77-47bfebb7fb2e"
JOE1 = "d6864f27-532d-4912-af81-d710d58b1f01"
JOE2 = "11111111-532d-4912-af81-d710d58b1f01"
NAMES = {CHAINZ: "2 Chainz", BACH: "Johann Sebastian Bach", MARLEY: "Bob Marley", WAILERS: "Bob Marley & The Wailers",
         JOE1: "Joe", JOE2: "Joe"}


def rg(n):
    return f"00000000-0000-0000-0000-{n:012d}"


def rec(n):
    return f"10000000-0000-0000-0000-{n:012d}"


def write_flac(path, *, track=1, mbid_ids=(CHAINZ,), credit="2 Chainz", rgid=rg(1), trackid=None, samples=44100,
               single=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    packed = (44100 << 44) | (1 << 41) | (15 << 36) | samples
    info = struct.pack(">HH", 4096, 4096) + b"\x00" * 6 + packed.to_bytes(8, "big") + b"\x00" * 16
    with open(path, "wb") as f:
        f.write(b"fLaC" + bytes([0x80]) + len(info).to_bytes(3, "big") + info)
    mf = MediaFile(path)
    mf.title, mf.track, mf.disc = f"Track {track}", track, 1
    mf.albumartist, mf.artist, mf.album = credit, credit, "Album"
    mf.mb_releasegroupid = rgid
    mf.mb_trackid = trackid or rec(track)
    if mbid_ids:
        mf.mb_albumartistids = list(mbid_ids)
        mf.mb_albumartistid = single if single is not None else mbid_ids[0]
    mf.save()


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def tree(root):
    out = {}
    for cur, _dirs, files in os.walk(root):
        for name in files:
            p = os.path.join(cur, name)
            out[os.path.relpath(p, root)] = sha(p)
    return out


class _Bridge(BeetsAdapter):
    """The real BeetsAdapter wire path over Flask's test client."""

    def __init__(self, client):
        super().__init__()
        self._client = client

    def _request(self, method, path, params=None, json_data=None, headers=None, timeout=None):
        response = self._client.open(path, method=method, json=json_data, query_string=params,
                                     headers={"Authorization": f"Bearer {TOKEN}", **(headers or {})})
        body = response.get_json(silent=True)
        if response.status_code >= 400:
            raise BeetsAdapterError(f"{response.status_code} {body}", error_code=(body or {}).get("error_code") or "BEETS_ERROR",
                                    status_code=response.status_code)
        return body


class Library_(unittest.TestCase):
    """A disposable library shaped like the 2 Chainz inventory."""

    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="artist_consolidation_")
        self.music = os.path.join(self.td, "music")
        os.makedirs(self.music)
        self._old_dir = beets_config["directory"].get()
        beets_config["directory"] = self.music
        self.lib = Library(os.path.join(self.td, "library.blb"), directory=self.music)
        self.plugin = WebManagerPlugin()
        set_api_key(TOKEN)
        ops_mod.set_allowed_roots([self.music])
        set_quarantine_root(os.path.join(self.td, "quarantine"))
        beets_web_app.config["lib"] = self.lib
        beets_web_app.config["TESTING"] = True
        self._old_paths = beets_web_app.config.get("INCLUDE_PATHS", False)
        beets_web_app.config["INCLUDE_PATHS"] = True
        self.adapter = _Bridge(beets_web_app.test_client())
        self.store = TransactionStore(os.path.join(self.td, "transactions"))
        resource_locks.set_locks(resource_locks.ResourceLocks(Path(self.td) / "locks"))
        self.cache = canonical_artist.ArtistNameCache(Path(self.td) / "names.json")
        patches = [
            mock.patch.object(app_runtime, "MUSIC_ROOT", self.music),
            mock.patch.object(canonical_artist, "_fetch_artist", side_effect=lambda m: {"id": m, "name": NAMES[m]}),
            mock.patch.object(canonical_artist, "default_cache", return_value=self.cache),
            mock.patch.object(canonical_artist, "_pace_musicbrainz", lambda: None),
            mock.patch.object(ac, "review_path", return_value=os.path.join(self.td, "review.json")),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.proofs = {}      # basename -> proven
        self.lidarr_calls = []
        self.plex_calls = []
        self.lidarr_result = {"ok": True, "outcome": "confirmed"}
        self.plex_result = {"ok": True, "outcome": "confirmed", "stale_old_paths": []}
        self._build()

    def tearDown(self):
        beets_config["directory"] = self._old_dir
        beets_web_app.config["INCLUDE_PATHS"] = self._old_paths
        ops_mod.set_allowed_roots(None)
        set_quarantine_root(None)
        set_api_key(None)
        resource_locks.set_locks(None)
        try:
            self.lib._connection().close()
        except Exception:
            pass
        shutil.rmtree(self.td, ignore_errors=True)

    # -- fixture -----------------------------------------------------------
    def p(self, *parts):
        return os.path.join(self.music, *parts)

    def add_tracked(self, paths):
        items = [Item.from_path(p) for p in paths]
        album = self.lib.add_album(items)
        self.lib._connection().commit()
        return album

    def _build(self):
        canon = f"2 Chainz ({CHAINZ})"
        # Lidarr's canonical folder: an untracked "It's a Vibe" and "Long Story Short".
        write_flac(self.p(canon, f"It's a Vibe (2017) {{{rg(1)}}}", "01 - Vibe.flac"), track=1, rgid=rg(1))
        write_flac(self.p(canon, f"Long Story Short (2023) {{{rg(2)}}}", "01 - Long.flac"), track=1, rgid=rg(2),
                   samples=40000)
        with open(self.p(canon, f"Long Story Short (2023) {{{rg(2)}}}", "cover.jpg"), "wb") as f:
            f.write(b"canonical cover")
        # 1. Byte-identical duplicate, tracked by Beets in a feat. credit folder -> repoint + quarantine.
        vibe_dir = self.p(f"2 Chainz feat. Ty Dolla $ign ({CHAINZ})", f"It's a Vibe (2017) {{{rg(1)}}}")
        os.makedirs(vibe_dir)
        shutil.copy2(self.p(canon, f"It's a Vibe (2017) {{{rg(1)}}}", "01 - Vibe.flac"),
                     os.path.join(vibe_dir, "01 Vibe.flac"))
        self.vibe_album = self.add_tracked([os.path.join(vibe_dir, "01 Vibe.flac")])
        # 2. Genuine collaboration (2 Chainz & Lil Wayne), same RG, different bytes, no proof -> review.
        lss = self.p(f"2 Chainz & Lil Wayne ({CHAINZ})", f"Long Story Short (2023) {{{rg(2)}}}")
        write_flac(os.path.join(lss, "01 Long.flac"), track=1, rgid=rg(2), mbid_ids=(CHAINZ, WAYNE),
                   credit="2 Chainz & Lil Wayne")
        self.add_tracked([os.path.join(lss, "01 Long.flac")])
        # 3. A whole tracked album with a disc folder and cover art -> moved file by file.
        fut = self.p(f"2 Chainz & Future ({CHAINZ})", f"Collab (2016) {{{rg(3)}}}")
        write_flac(os.path.join(fut, "01 One.flac"), track=1, rgid=rg(3), credit="2 Chainz & Future")
        write_flac(os.path.join(fut, "CD2", "01 Two.flac"), track=2, rgid=rg(3), credit="2 Chainz & Future")
        with open(os.path.join(fut, "cover.jpg"), "wb") as f:
            f.write(b"future cover")
        self.future_album = self.add_tracked([os.path.join(fut, "01 One.flac"), os.path.join(fut, "CD2", "01 Two.flac")])
        self.future_album.artpath = os.fsencode(os.path.join(fut, "cover.jpg"))
        self.future_album.store()
        # 4. An untracked Lidarr-style album in a credit folder -> one folder rename.
        write_flac(self.p(f"2 Chainz feat. Ye ({CHAINZ})", f"Untracked (2019) {{{rg(4)}}}", "01.flac"),
                   track=1, rgid=rg(4), credit="2 Chainz feat. Ye")
        # 5. Missing MBID tags in a credit folder -> review, folder kept.
        write_flac(self.p(f"2 Chainz feat. Drake ({CHAINZ})", f"No Ids (2020) {{{rg(5)}}}", "01.flac"),
                   track=1, rgid=rg(5), mbid_ids=())
        # 6. Composer-first classical credit -> the composer's folder (created).
        write_flac(self.p(f"Johann Sebastian Bach; Glenn Gould ({BACH})", f"Inventions (1964) {{{rg(6)}}}", "01.flac"),
                   track=1, rgid=rg(6), mbid_ids=(BACH, GOULD), credit="Johann Sebastian Bach; Glenn Gould")
        # 7. Cross-artist album in another MBID's folder -> folder_mbid_conflict.
        write_flac(self.p(f"Bob Marley ({MARLEY})", f"Legend (1984) {{{rg(7)}}}", "01.flac"),
                   track=1, rgid=rg(7), mbid_ids=(WAILERS,), credit="Bob Marley & The Wailers")
        # 8. Same name, different MBIDs: never grouped, never merged.
        write_flac(self.p(f"Joe ({JOE1})", f"A (2000) {{{rg(8)}}}", "01.flac"), track=1, rgid=rg(8),
                   mbid_ids=(JOE1,), credit="Joe")
        write_flac(self.p(f"Joe ({JOE2})", f"B (2001) {{{rg(9)}}}", "01.flac"), track=1, rgid=rg(9),
                   mbid_ids=(JOE2,), credit="Joe")
        # 9. No MBID in the folder name.
        write_flac(self.p("tpain", "Loose (2009)", "01.flac"), track=1, rgid=rg(10), mbid_ids=())
        self.canon = self.p(canon)

    # -- fakes -------------------------------------------------------------
    def kw(self):
        return dict(adapter=self.adapter, store=self.store,
                    lidarr_snapshot=self.fake_lidarr_snapshot, lidarr_rescan=self.fake_rescan,
                    plex_snapshot=self.fake_plex_snapshot, plex_rescan=self.fake_plex_rescan)

    def preview(self, **extra):
        return ac.preview(self.music, adapter=self.adapter, store=self.store,
                          lidarr_snapshot=self.fake_lidarr_snapshot,
                          lidarr_root=lambda: ("/data/media/music", "LIDARR_MUSIC_ROOT"),
                          proof=lambda drop, keep, rid: {"proven": self.proofs.get(os.path.basename(drop), False),
                                                         "kind": "acoustid", "reason": "test"}, **extra)

    def fake_lidarr_snapshot(self, artists, all_artists=False):
        return {"ok": True, "outcome": "confirmed", "artists": {"7": {
            "lidarr_id": 7, "mbid": CHAINZ, "name": "2 Chainz", "path": f"/data/media/music/2 Chainz ({CHAINZ})",
            "track_file_count": 2, "track_count": 2, "missing_count": 0, "size_on_disk": 1}}, "not_in_lidarr": []}

    def fake_rescan(self, artists, *, before, extra_folders=()):
        self.lidarr_calls.append({"artists": list(artists), "before": before, "extra_folders": list(extra_folders)})
        return dict(self.lidarr_result)

    def fake_plex_snapshot(self, folders):
        return {"ok": True, "outcome": "confirmed", "folders": list(folders), "tracks": {}, "section_key": "1",
                "path_map": {}}

    def fake_plex_rescan(self, moves, *, before):
        self.plex_calls.append({"moves": dict(moves), "before": before})
        return dict(self.plex_result)


class PlanTests(Library_):
    def test_preview_changes_nothing_and_classifies_every_folder(self):
        before = tree(self.music)
        res = self.preview()
        self.assertEqual(tree(self.music), before)
        self.assertEqual(res["report"]["artist_folders"], 11)
        self.assertEqual(res["report"]["managers"]["lidarr"], 1)  # only Lidarr's own artist path
        by_name = {f["name"]: f for f in res["folders"]}
        self.assertEqual(by_name[f"2 Chainz feat. Ty Dolla $ign ({CHAINZ})"]["manager"], "beets")
        self.assertEqual(by_name[f"2 Chainz feat. Ye ({CHAINZ})"]["manager"], "none")
        self.assertEqual(res["report"]["duplicate_folders"]["total"], 6)
        reasons = {os.path.relpath(u["path"], self.music): u["reason"] for u in res["unresolved"]}
        self.assertEqual(reasons["tpain"], ac.NO_FOLDER_MBID)
        self.assertEqual(reasons[os.path.join(f"Bob Marley ({MARLEY})", f"Legend (1984) {{{rg(7)}}}")],
                         canonical_artist.FOLDER_MBID_CONFLICT)
        self.assertEqual(reasons[os.path.join(f"2 Chainz feat. Drake ({CHAINZ})", f"No Ids (2020) {{{rg(5)}}}")],
                         canonical_artist.MISSING_MBID)
        self.assertEqual(reasons[os.path.join(f"2 Chainz & Lil Wayne ({CHAINZ})", f"Long Story Short (2023) {{{rg(2)}}}")],
                         ac.DUPLICATE_UNPROVEN)

    def test_batches_only_by_mbid_and_same_name_artists_stay_apart(self):
        res = self.preview()
        self.assertEqual(sorted(b["mbid"] for b in res["batches"]), sorted([CHAINZ, BACH]))
        self.assertFalse(any(b["mbid"] in (JOE1, JOE2) for b in res["batches"]))
        chainz = next(b for b in res["batches"] if b["mbid"] == CHAINZ)
        self.assertEqual(chainz["canonical_folder"], self.canon)
        moves = {os.path.basename(os.path.dirname(m["source"])): m for m in chainz["moves"]}
        self.assertEqual(set(moves), {f"2 Chainz feat. Ty Dolla $ign ({CHAINZ})", f"2 Chainz & Future ({CHAINZ})",
                                      f"2 Chainz feat. Ye ({CHAINZ})"})
        vibe = moves[f"2 Chainz feat. Ty Dolla $ign ({CHAINZ})"]
        self.assertEqual(vibe["collision"]["rg"], rg(1))
        self.assertEqual(vibe["verified_mbid"], CHAINZ)
        self.assertTrue(vibe["tracked"])
        self.assertEqual([c["action"] for c in chainz["collisions"]], ["quarantine"])
        self.assertEqual(chainz["collisions"][0]["proof"], "bytes")
        self.assertFalse(moves[f"2 Chainz feat. Ye ({CHAINZ})"]["tracked"])
        # Folders whose albums all left are removed; the review ones are kept.
        removed = {os.path.basename(p) for p in chainz["folders_removed"]}
        self.assertIn(f"2 Chainz & Future ({CHAINZ})", removed)
        self.assertNotIn(f"2 Chainz & Lil Wayne ({CHAINZ})", removed)
        self.assertNotIn(f"2 Chainz feat. Drake ({CHAINZ})", removed)
        bach = next(b for b in res["batches"] if b["mbid"] == BACH)
        self.assertEqual(os.path.basename(bach["canonical_folder"]), f"Johann Sebastian Bach ({BACH})")
        self.assertFalse(bach["canonical_folder_exists"])

    def test_pilot_scope_and_preview_only(self):
        res = self.preview(artist_mbid=CHAINZ, create_transactions=False)
        self.assertEqual([b["mbid"] for b in res["batches"]], [CHAINZ])
        self.assertNotIn("operation_id", res["batches"][0])
        self.assertEqual(self.store.list()[1], 0)

    def test_acoustid_proof_quarantines_and_lidarr_path_mismatch_refuses(self):
        self.proofs["01 Long.flac"] = True
        res = self.preview(artist_mbid=CHAINZ)
        chainz = res["batches"][0]
        self.assertIn("acoustid", [c.get("proof") for c in chainz["collisions"]])
        # Lidarr keeps the artist somewhere else: nothing for this MBID moves.
        with mock.patch.object(self, "fake_lidarr_snapshot", lambda a, **k: {"ok": True, "artists": {"7": {
                "lidarr_id": 7, "mbid": CHAINZ, "path": "/data/media/music/Two Chainz"}}}):
            res = self.preview(artist_mbid=CHAINZ)
        self.assertEqual(res["batches"], [])
        self.assertTrue(any(u["reason"] == ac.LIDARR_PATH_DIFFERS for u in res["unresolved"]))

    def test_lidarr_unreadable_refuses_the_preview(self):
        with mock.patch.object(self, "fake_lidarr_snapshot", lambda a, **k: {"ok": False, "outcome": "unavailable"}):
            with self.assertRaises(ac.ConsolidationError) as ctx:
                self.preview()
        self.assertEqual(ctx.exception.code, "lidarr_unavailable")

    def test_artwork_name_collision_is_kept_not_overwritten(self):
        self.proofs["01 Long.flac"] = True
        lss = self.p(f"2 Chainz & Lil Wayne ({CHAINZ})", f"Long Story Short (2023) {{{rg(2)}}}")
        with open(os.path.join(lss, "cover.jpg"), "wb") as f:
            f.write(b"a different cover")
        chainz = self.preview(artist_mbid=CHAINZ)["batches"][0]
        self.assertIn({"path": os.path.join(lss, "cover.jpg"), "reason": "artwork_name_collision",
                       "existing": os.path.join(self.canon, f"Long Story Short (2023) {{{rg(2)}}}", "cover.jpg")},
                      chainz["leftovers"])
        self.assertNotIn(os.path.dirname(lss), chainz["folders_removed"])

    def test_conflicting_mbids_and_audio_name_collision_go_to_review(self):
        odd = self.p(f"2 Chainz feat. Ye ({CHAINZ})", f"Odd (2021) {{{rg(11)}}}", "01.flac")
        write_flac(odd, track=1, rgid=rg(11))
        item = next(iter(self.add_tracked([odd]).items()))
        item.mb_albumartistid = WAYNE  # the Beets row disagrees with its own multi-value field
        item.mb_albumartistids = [CHAINZ]
        item.store()
        # Same RG folder in the canonical folder, same file name, a different track number: never overwritten.
        write_flac(self.p(f"2 Chainz ({CHAINZ})", f"Untracked (2019) {{{rg(4)}}}", "01.flac"), track=9, rgid=rg(4))
        res = self.preview(artist_mbid=CHAINZ)
        reasons = {os.path.basename(u["path"]): u["reason"] for u in res["unresolved"]}
        self.assertEqual(reasons[f"Odd (2021) {{{rg(11)}}}"], canonical_artist.CONFLICTING_MBIDS)
        self.assertEqual(reasons[f"Untracked (2019) {{{rg(4)}}}"], ac.FILE_NAME_COLLISION)

    def test_import_after_consolidation_resolves_to_the_canonical_folder(self):
        # Stub for the $canonical_artist path field: the same resolver call an
        # import makes for a feat. credit gives the consolidated folder.
        settings = ac.resolver_settings(self.adapter)
        self.assertEqual(settings["drive_sep_replace"], beets_config["drive_sep_replace"].as_str())
        res = canonical_artist.resolve([CHAINZ], "2 Chainz feat. Drake", mb_albumartistid=CHAINZ, **settings)
        self.assertEqual(os.path.join(self.music, res.folder_name), self.canon)


@needs_pinned_fs
class ApplyTests(Library_):
    def _apply_chainz(self, **kw):
        res = self.preview(artist_mbid=CHAINZ)
        op = res["batches"][0]["operation_id"]
        return op, ac.apply_batch(op, **{**self.kw(), **kw})

    def test_apply_moves_tracked_and_untracked_and_reconciles(self):
        vibe_item = next(iter(self.vibe_album.items()))
        vibe_tags = dict(MediaFile(os.fsdecode(vibe_item.path)).as_dict())
        op, res = self._apply_chainz()
        self.assertTrue(res["ok"], res)
        # Tracked album moved file by file; DB paths and artpath follow.
        fut_new = os.path.join(self.canon, f"Collab (2016) {{{rg(3)}}}")
        rows = {os.path.basename(os.fsdecode(i.path)): os.fsdecode(i.path) for i in self.lib.get_album(self.future_album.id).items()}
        self.assertEqual(rows, {"01 One.flac": os.path.join(fut_new, "01 One.flac"),
                                "01 Two.flac": os.path.join(fut_new, "CD2", "01 Two.flac")})
        self.assertEqual(os.fsdecode(self.lib.get_album(self.future_album.id).artpath), os.path.join(fut_new, "cover.jpg"))
        # Untracked Lidarr-style album renamed as one folder.
        self.assertTrue(os.path.isfile(os.path.join(self.canon, f"Untracked (2019) {{{rg(4)}}}", "01.flac")))
        # Byte-identical duplicate: the row points at Lidarr's file; the copy is quarantined, not deleted.
        kept = os.path.join(self.canon, f"It's a Vibe (2017) {{{rg(1)}}}", "01 - Vibe.flac")
        self.assertEqual(os.fsdecode(self.lib.get_item(vibe_item.id).path), kept)
        quarantined = [p for p in Path(self.td, "quarantine").rglob("*01 Vibe.flac")]
        self.assertEqual(len(quarantined), 1)
        self.assertEqual(MediaFile(kept).as_dict()["mb_albumartistids"], vibe_tags["mb_albumartistids"])
        # Emptied credit folders are gone; the review folders stay.
        self.assertFalse(os.path.exists(self.p(f"2 Chainz & Future ({CHAINZ})")))
        self.assertFalse(os.path.exists(self.p(f"2 Chainz feat. Ty Dolla $ign ({CHAINZ})")))
        self.assertTrue(os.path.isdir(self.p(f"2 Chainz & Lil Wayne ({CHAINZ})")))
        # Lidarr rescan covers the emptied source folders; Plex got the moved audio.
        self.assertEqual(self.lidarr_calls[0]["artists"], [CHAINZ])
        self.assertIn(self.p(f"2 Chainz & Future ({CHAINZ})"), self.lidarr_calls[0]["extra_folders"])
        moves = self.plex_calls[0]["moves"]
        self.assertEqual(moves[os.path.join(self.p(f"2 Chainz feat. Ty Dolla $ign ({CHAINZ})"),
                                            f"It's a Vibe (2017) {{{rg(1)}}}", "01 Vibe.flac")], kept)
        before_folders = self.plex_calls[0]["before"]["folders"]
        self.assertTrue(all(os.path.dirname(old) in before_folders for old in moves))
        self.assertEqual(self.store.get(op)["status"], "Completed")

    def test_second_run_is_idempotent(self):
        self._apply_chainz()
        again = self.preview(artist_mbid=CHAINZ)
        self.assertEqual(again["batches"], [])
        reasons = sorted(u["reason"] for u in again["unresolved"])
        self.assertEqual(reasons, sorted([canonical_artist.MISSING_MBID, ac.DUPLICATE_UNPROVEN]))

    def test_rollback_restores_every_path_byte_and_row(self):
        before_tree = tree(self.music)
        before_rows = sorted((i.id, os.fsdecode(i.path)) for i in self.lib.items())
        before_art = os.fsdecode(self.lib.get_album(self.future_album.id).artpath)
        op, res = self._apply_chainz()
        self.assertTrue(res["ok"])
        out = ac.rollback(op, **self.kw())
        self.assertTrue(out["ok"], out)
        self.assertEqual(tree(self.music), before_tree)
        self.assertEqual(sorted((i.id, os.fsdecode(i.path)) for i in self.lib.items()), before_rows)
        self.assertEqual(os.fsdecode(self.lib.get_album(self.future_album.id).artpath), before_art)
        self.assertEqual(self.store.get(op)["status"], "Rolled Back")

    def test_interrupted_apply_resumes_after_restart(self):
        res = self.preview(artist_mbid=CHAINZ)
        op = res["batches"][0]["operation_id"]
        real = ac._run_step
        calls = []

        class Stop(BaseException):
            pass

        def crash(ad, key, step):
            calls.append(key)
            if len(calls) == 4:
                raise Stop()
            return real(ad, key, step)
        with mock.patch.object(ac, "_run_step", crash):
            with self.assertRaises(Stop):
                ac.apply_batch(op, **self.kw())
        self.assertEqual(self.store.get(op)["status"], "Running")
        recovery.sweep(adapter=self.adapter, store=self.store, before=10 ** 12)
        self.assertEqual(self.store.get(op)["status"], "Recovery Required")
        out = ac.apply_batch(op, **self.kw())
        self.assertTrue(out["ok"], out)
        self.assertTrue(os.path.isfile(os.path.join(self.canon, f"Collab (2016) {{{rg(3)}}}", "01 One.flac")))
        self.assertEqual(ac.apply_batch(op, **self.kw())["idempotent"], True)

    def test_rejected_lidarr_rescan_stops_the_run(self):
        self.lidarr_result = {"ok": False, "outcome": "rejected", "error": "Lidarr refused the request"}
        ops = [b["operation_id"] for b in self.preview()["batches"]]
        self.assertEqual(len(ops), 2)
        out = ac.apply_batches(ops, [], **self.kw())
        self.assertFalse(out["ok"])
        self.assertEqual(len(out["batches"]), 1)  # the second batch never ran
        self.assertEqual(out["stopped"]["stops"][0], {"integration": "lidarr", "outcome": "rejected",
                                                      "error": "Lidarr refused the request"})
        self.assertEqual(self.store.get(ops[1])["status"], "Preview")
        # A retry reruns only the reconcile, never the moves.
        self.lidarr_result = {"ok": True, "outcome": "confirmed"}
        retry = ac.apply_batch(out["batches"][0]["operation_id"], **self.kw())
        self.assertTrue(retry["ok"])

    def test_plex_stale_old_paths_after_recheck_stop(self):
        self.plex_result = {"ok": True, "outcome": "confirmed", "stale_old_paths": ["/old"]}
        op, res = self._apply_chainz()
        self.assertFalse(res["ok"])
        self.assertEqual(len(self.plex_calls), 2)  # one re-check
        self.assertEqual(res["stops"][0]["outcome"], "stale_old_paths")

    def test_snapshot_failure_moves_nothing(self):
        before = tree(self.music)
        op, res = self._apply_chainz(lidarr_snapshot=lambda a, **k: {"ok": False, "outcome": "unavailable"})
        self.assertFalse(res["ok"])
        self.assertFalse(res["mutated"])
        self.assertEqual(tree(self.music), before)

    def test_unconfigured_integrations_are_skipped(self):
        op, res = self._apply_chainz(lidarr_snapshot=lambda a, **k: {"ok": False, "outcome": "not_configured"},
                                     plex_snapshot=lambda f: {"ok": False, "outcome": "not_configured"})
        self.assertTrue(res["ok"], res)
        self.assertEqual(self.lidarr_calls, [])
        self.assertEqual(self.plex_calls, [])

    def test_changed_file_refuses_the_step(self):
        res = self.preview(artist_mbid=CHAINZ)
        op = res["batches"][0]["operation_id"]
        with open(self.p(f"2 Chainz & Future ({CHAINZ})", f"Collab (2016) {{{rg(3)}}}", "01 One.flac"), "ab") as f:
            f.write(b"changed")
        out = ac.apply_batch(op, **self.kw())
        self.assertFalse(out["ok"])
        self.assertEqual(out["code"], "step_failed")
        self.assertEqual(self.store.get(op)["status"], "Failed")
        undo = ac.rollback(op, **self.kw())
        self.assertTrue(undo["ok"], undo)
        self.assertFalse(os.path.exists(os.path.join(self.canon, f"Collab (2016) {{{rg(3)}}}")))



class RouteTests(unittest.TestCase):
    """The HTTP entry points validate before any job starts."""

    @classmethod
    def setUpClass(cls):
        import app as app_module
        try:
            from tests._app_family import patch_app_family
        except ImportError:  # pragma: no cover
            from _app_family import patch_app_family
        cls.app_module = app_module
        cls.patcher = patch_app_family(app_module, "_security_auth_disabled", return_value=True)
        cls.patcher.start()
        cls.client = app_module.app.test_client()

    @classmethod
    def tearDownClass(cls):
        cls.patcher.stop()

    def post(self, url, body):
        return self.client.post(url, json=body, headers={"X-Beets-CSRF": "1"})

    def test_apply_refuses_ids_of_another_family(self):
        import routes_cleanup
        with mock.patch.object(routes_cleanup.transactions, "get",
                               return_value={"metadata": {"mutation_family": "folder_cleanup_v1"}}), \
                mock.patch.object(routes_cleanup.jobs, "start_python") as start:
            res = self.post("/api/clean/artist-consolidation/apply", {"operation_ids": ["txn_1_aaaaaaaaaaaa"]})
        self.assertEqual(res.status_code, 400)
        start.assert_not_called()
        self.assertEqual(self.post("/api/clean/artist-consolidation/apply", {"operation_ids": []}).status_code, 400)

    def test_unknown_or_invalid_id_is_400_not_500(self):
        for bad in ("txn_1_aaaaaaaaaaaa", "../../etc/passwd", "x"):
            res = self.post("/api/clean/artist-consolidation/apply", {"operation_ids": [bad]})
            self.assertEqual(res.status_code, 400, bad)

    def test_preview_and_alias_confirm_need_an_mbid_not_a_name(self):
        self.assertEqual(self.post("/api/clean/artist-consolidation/preview", {"artist_mbid": "2 Chainz"}).status_code, 400)
        res = self.post("/api/library/confirm-artist-alias", {"source_artist": "Tity Boi", "canonical_artist": "2 Chainz"})
        self.assertEqual(res.status_code, 400)

    def test_rollback_eligibility(self):
        from routes_maintenance import rollback_eligibility
        meta = {"mutation_family": ac.FAMILY, "done": [0]}
        self.assertTrue(rollback_eligibility({"status": "Recovery Required", "metadata": meta})["allowed"])
        self.assertTrue(rollback_eligibility({"status": "Completed", "metadata": meta})["allowed"])
        self.assertEqual(rollback_eligibility({"status": "Completed", "metadata": {**meta, "done": []}})["code"],
                         "not_applied")
        self.assertEqual(rollback_eligibility({"status": "Rolled Back", "metadata": meta})["code"],
                         "already_rolled_back")
        self.assertEqual(rollback_eligibility({"status": "Preview", "metadata": meta})["code"], "not_completed")

    def test_review_list_is_exposed_read_only(self):
        import routes_library
        td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, td, True)
        path = os.path.join(td, "review.json")
        ac.record_review(td, [{"path": os.path.join(td, f"Joe ({JOE1})"), "reason": ac.SYMLINK}], path=path)
        rules = [r for r in self.app_module.app.url_map.iter_rules() if r.rule == "/api/library/artist-id-groups"]
        self.assertEqual([sorted(r.methods - {"HEAD", "OPTIONS"}) for r in rules], [["GET"]])
        with mock.patch.object(routes_library, "MUSIC_ROOT", td), \
                mock.patch.object(ac, "review_path", return_value=path), \
                mock.patch.object(routes_library.jobs, "start_python") as start:
            data = self.client.get("/api/library/artist-id-groups").get_json()
        start.assert_not_called()
        self.assertEqual(data["consolidation_review"], ac.load_review(path))
        self.assertEqual(data["consolidation_review"][0]["reason"], ac.SYMLINK)
        self.assertEqual(os.listdir(td), ["review.json"])  # nothing else written

    def test_artist_id_groups_groups_only_by_mbid(self):
        import routes_library
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        for name in (f"2 Chainz ({CHAINZ})", f"2 Chainz & Future ({CHAINZ})", f"Joe ({JOE1})", f"Joe ({JOE2})", "Joe"):
            os.makedirs(os.path.join(root, name, "Album"))
        with mock.patch.object(routes_library, "MUSIC_ROOT", root):
            data = self.client.get("/api/library/artist-id-groups").get_json()
        self.assertEqual([g["mb_artistid"] for g in data["groups"]], [CHAINZ])
        self.assertEqual(sorted(n["folder"] for n in data["groups"][0]["names"]),
                         sorted([f"2 Chainz ({CHAINZ})", f"2 Chainz & Future ({CHAINZ})"]))



def _symlink_or_skip(test, target, link):
    try:
        os.symlink(target, link, target_is_directory=os.path.isdir(target))
    except (OSError, NotImplementedError):
        test.skipTest("symlinks are not available here")


class FailClosedTests(Library_):
    """QA round 2 on #1007: refusals that must hold."""

    def _lidarr(self, rows):
        return lambda a, **k: {"ok": True, "outcome": "confirmed", "not_in_lidarr": [],
                          "artists": {str(i): r for i, r in enumerate(rows)}}

    def test_lidarr_path_off_the_music_root_plans_nothing(self):
        # QA probe: Lidarr keeps 2 Chainz in a source folder, and
        # LIDARR_MUSIC_ROOT does not match Lidarr's paths.
        lid = self._lidarr([{"lidarr_id": 7, "mbid": CHAINZ, "path": f"/data/media/music/2 Chainz & Future ({CHAINZ})"}])
        with mock.patch.object(self, "fake_lidarr_snapshot", lid):
            good = self.preview(artist_mbid=CHAINZ, create_transactions=False)
            self.assertEqual(good["batches"], [])
            self.assertIn(ac.LIDARR_PATH_DIFFERS, {u["reason"] for u in good["unresolved"]})
            with mock.patch.object(ac.library_reconcile, "lidarr_music_root", lambda: ("/wrong/root", "x")):
                with self.assertRaises(ac.ConsolidationError) as ctx:
                    ac.preview(self.music, adapter=self.adapter, store=self.store, artist_mbid=CHAINZ,
                               create_transactions=False, lidarr_snapshot=lid,
                               lidarr_root=lambda: ("/wrong/root", "x"))
        self.assertEqual(ctx.exception.code, ac.LIDARR_PATH_UNMAPPED)

    def test_one_unmapped_lidarr_artist_gets_no_batch(self):
        lid = self._lidarr([
            {"lidarr_id": 7, "mbid": CHAINZ, "path": "/somewhere/else/2 Chainz"},
            {"lidarr_id": 8, "mbid": BACH, "path": f"/data/media/music/Johann Sebastian Bach ({BACH})"}])
        with mock.patch.object(self, "fake_lidarr_snapshot", lid):
            res = self.preview(create_transactions=False)
        self.assertNotIn(CHAINZ, [b["mbid"] for b in res["batches"]])
        self.assertIn(BACH, [b["mbid"] for b in res["batches"]])
        unmapped = {u["path"] for u in res["unresolved"] if u["reason"] == ac.LIDARR_PATH_UNMAPPED}
        self.assertEqual(unmapped, {f["path"] for f in res["folders"] if f["mbid"] == CHAINZ})

    def test_symlinked_or_file_canonical_folder_is_refused(self):
        dest = self.p(f"Johann Sebastian Bach ({BACH})")
        elsewhere = os.path.join(self.td, "elsewhere")
        os.makedirs(elsewhere)
        _symlink_or_skip(self, elsewhere, dest)
        res = self.preview(artist_mbid=BACH, create_transactions=False)
        self.assertEqual(res["batches"], [])
        self.assertEqual({u["reason"] for u in res["unresolved"]}, {ac.SYMLINK})
        self.assertIn(self.p(f"Johann Sebastian Bach; Glenn Gould ({BACH})", f"Inventions (1964) {{{rg(6)}}}"),
                      [u["path"] for u in res["unresolved"]])
        os.unlink(dest)
        with open(dest, "w") as f:
            f.write("not a folder")
        res = self.preview(artist_mbid=BACH, create_transactions=False)
        self.assertEqual({u["reason"] for u in res["unresolved"]}, {ac.SYMLINK})
        self.assertIn(self.p(f"Johann Sebastian Bach; Glenn Gould ({BACH})", f"Inventions (1964) {{{rg(6)}}}"),
                      [u["path"] for u in res["unresolved"]])
        self.assertEqual(os.listdir(elsewhere), [])

    def test_symlinked_album_target_is_refused(self):
        dest = self.p(f"Johann Sebastian Bach ({BACH})")
        os.makedirs(dest)
        elsewhere = os.path.join(self.td, "elsewhere")
        os.makedirs(elsewhere)
        _symlink_or_skip(self, elsewhere, os.path.join(dest, f"Inventions (1964) {{{rg(6)}}}"))
        res = self.preview(artist_mbid=BACH, create_transactions=False)
        self.assertEqual(res["batches"], [])
        self.assertEqual({u["reason"] for u in res["unresolved"]}, {ac.SYMLINK})
        self.assertIn(self.p(f"Johann Sebastian Bach; Glenn Gould ({BACH})", f"Inventions (1964) {{{rg(6)}}}"),
                      [u["path"] for u in res["unresolved"]])

    def test_a_new_preview_supersedes_the_old_one(self):
        first = self.preview(artist_mbid=CHAINZ)["batches"][0]["operation_id"]
        second = self.preview(artist_mbid=CHAINZ)
        self.assertEqual(second["report"]["superseded"], [first])
        old = self.store.get(first)
        self.assertEqual(old["status"], "Cancelled")
        self.assertEqual(ac.apply_batch(first, **self.kw())["code"], "superseded")
        self.assertEqual(self.store.get(second["batches"][0]["operation_id"])["status"], "Preview")
        # A preview of another artist leaves this one alone.
        self.preview(artist_mbid=BACH)
        self.assertEqual(self.store.get(second["batches"][0]["operation_id"])["status"], "Preview")

    def test_collision_preview_shows_both_copies(self):
        self.proofs["01 Long.flac"] = True
        res = self.preview(artist_mbid=CHAINZ, create_transactions=False)
        pairs = [c for c in res["batches"][0]["collisions"] if c["action"] == "quarantine"]
        self.assertTrue(pairs)
        for c in pairs:
            self.assertEqual(c["copy"]["format"], "FLAC")
            self.assertEqual(c["kept_copy"]["format"], "FLAC")
            self.assertIn("bitrate", c["kept_copy"])

    def test_names_are_refreshed_only_when_stale(self):
        seen = []

        def spy(*a, **kw):
            seen.append(kw["refresh"])
            return canonical_artist.resolve(*a, **kw)
        self.preview(artist_mbid=CHAINZ, create_transactions=False, resolve=spy, name_fetched_at=lambda m: None)
        self.assertNotIn(True, seen)  # a miss: resolve() fetches without a forced refresh
        seen.clear()
        self.preview(artist_mbid=CHAINZ, create_transactions=False, resolve=spy,
                     name_fetched_at=lambda m: __import__("time").time())
        self.assertNotIn(True, seen)
        seen.clear()
        self.preview(artist_mbid=CHAINZ, create_transactions=False, resolve=spy, name_fetched_at=lambda m: 1.0)
        self.assertEqual(seen.count(True), 1)  # stale: once per MBID per run
        with mock.patch.object(canonical_artist, "_fetch_artist", side_effect=AssertionError("no lookup")):
            self.preview(artist_mbid=CHAINZ, create_transactions=False)  # cached and fresh: no MusicBrainz call

    def test_failed_artpath_write_is_not_recorded_as_done(self):
        class Ad:
            def modify(self, *a, **kw):
                return {"success": True, "modified_items": 0, "modified_albums": 0}
        step = {"op": "set_artpath", "album_id": 99, "old": "/a.jpg", "new": "/b.jpg"}
        self.assertEqual(ac._run_step(Ad(), "k", step)[0], "ARTPATH_NOT_SET")
        self.assertEqual(ac._undo_step(Ad(), "k", step, {}), "ARTPATH_NOT_RESTORED")


@needs_pinned_fs
class FailClosedApplyTests(Library_):
    def test_interrupted_rollback_cannot_be_resumed_as_an_apply(self):
        op = self.preview(artist_mbid=CHAINZ)["batches"][0]["operation_id"]
        self.assertTrue(ac.apply_batch(op, **self.kw())["ok"])

        class Stop(BaseException):
            pass
        real, calls = ac._undo_step, []

        def crash(ad, key, step, result):
            calls.append(key)
            if len(calls) == 2:
                raise Stop()
            return real(ad, key, step, result)
        with mock.patch.object(ac, "_undo_step", crash):
            with self.assertRaises(Stop):
                ac.rollback(op, **self.kw())
        recovery.sweep(adapter=self.adapter, store=self.store, before=10 ** 12)
        tx = self.store.get(op)
        self.assertEqual(tx["status"], "Recovery Required")
        self.assertIn("roll it back again", tx["logs"][-1])
        self.assertEqual(ac.apply_batch(op, **self.kw())["code"], "rollback_in_progress")
        self.assertTrue(ac.rollback(op, **self.kw())["ok"])
        self.assertEqual(self.store.get(op)["status"], "Rolled Back")

    def test_quarantine_refuses_when_the_kept_copy_changed(self):
        drop = self.p(f"2 Chainz feat. Ye ({CHAINZ})", f"Untracked (2019) {{{rg(4)}}}", "01.flac")
        keep = self.p(f"2 Chainz ({CHAINZ})", f"It's a Vibe (2017) {{{rg(1)}}}", "01 - Vibe.flac")
        entry = {"path": drop, "sha256": sha(drop), "keep_path": keep, "keep_sha256": "0" * 64}
        with self.assertRaises(BeetsAdapterError):
            self.adapter.untracked_quarantine([entry], idempotency_key="qa3-drift")
        self.assertTrue(os.path.isfile(drop))
        entry["keep_sha256"] = sha(keep)
        res = self.adapter.untracked_quarantine([entry], idempotency_key="qa3-ok")
        self.assertTrue(res["success"])
        self.assertFalse(os.path.exists(drop))
        self.assertTrue(os.path.isfile(keep))




class FailClosedRound3Tests(Library_):
    """QA/security round 3 on #1007."""

    def test_folder_lidarr_keeps_under_another_mbid_is_never_moved(self):
        rows = [{"lidarr_id": 7, "mbid": CHAINZ, "path": f"/data/media/music/2 Chainz ({CHAINZ})"},
                {"lidarr_id": 9, "mbid": WAYNE, "path": f"/data/media/music/2 Chainz & Future ({CHAINZ})"}]

        def snap(mbids, all_artists=False):  # like the real one: only the requested MBIDs unless all_artists
            want = {m.lower() for m in mbids}
            return {"ok": True, "outcome": "confirmed", "not_in_lidarr": [],
                    "artists": {str(r["lidarr_id"]): r for r in rows if all_artists or r["mbid"] in want}}
        res = ac.preview(self.music, adapter=self.adapter, store=self.store, artist_mbid=CHAINZ,
                         create_transactions=False, lidarr_snapshot=snap,
                         lidarr_root=lambda: ("/data/media/music", "x"),
                         proof=lambda d, k, r: {"proven": False, "kind": "acoustid"})
        mgr = {f["name"]: f["manager"] for f in res["folders"]}
        self.assertIn(mgr[f"2 Chainz & Future ({CHAINZ})"], ("lidarr", "both"))
        moves = [m["source"] for b in res["batches"] for m in b["moves"]]
        self.assertEqual([m for m in moves if "& Future" in m], [])
        self.assertIn(ac.LIDARR_OWNED_SOURCE, {u["reason"] for u in res["unresolved"]})

    def test_canonical_folder_owned_by_another_lidarr_artist_is_refused(self):
        row = {"lidarr_id": 9, "mbid": WAYNE, "path": f"/data/media/music/2 Chainz ({CHAINZ})"}

        def snap(mbids, all_artists=False):
            return {"ok": True, "outcome": "confirmed", "not_in_lidarr": [],
                    "artists": {"9": row} if all_artists else {}}
        res = ac.preview(self.music, adapter=self.adapter, store=self.store, artist_mbid=CHAINZ,
                         create_transactions=False, lidarr_snapshot=snap,
                         lidarr_root=lambda: ("/data/media/music", "x"))
        self.assertEqual(res["batches"], [])
        self.assertIn(ac.LIDARR_PATH_DIFFERS, {u["reason"] for u in res["unresolved"]})

    def test_failed_stale_name_refresh_plans_nothing_for_the_artist(self):
        calls = []

        def spy(*a, **kw):
            calls.append(kw["refresh"])
            if kw["refresh"]:
                return canonical_artist.NeedsReview(canonical_artist.PROVIDER_UNAVAILABLE, {"mbid": CHAINZ})
            return canonical_artist.resolve(*a, **kw)
        self.cache.put(CHAINZ, "2 Chainz", "")
        res = self.preview(artist_mbid=CHAINZ, create_transactions=False, resolve=spy, name_fetched_at=lambda m: 1.0)
        self.assertEqual(calls, [True])  # no later album resolves from the stale name
        self.assertEqual(res["batches"], [])
        self.assertIn(ac.NAME_REFRESH_FAILED, {u["reason"] for u in res["unresolved"]})

    def test_no_new_plan_while_a_batch_of_that_artist_is_in_flight(self):
        op = self.preview(artist_mbid=CHAINZ)["batches"][0]["operation_id"]
        self.store.transition(op, "Preview", "Running")
        res = self.preview(artist_mbid=CHAINZ)
        self.assertEqual(res["batches"], [])
        self.assertEqual({u["reason"] for u in res["unresolved"]}, {ac.BATCH_IN_FLIGHT})
        self.assertEqual(res["report"]["superseded"], [])
        self.assertEqual(self.store.get(op)["status"], "Running")
        self.assertTrue(self.preview(artist_mbid=BACH)["batches"])  # other artists still plan

    def test_a_kept_copy_that_another_step_drops_refuses_the_batch(self):
        steps = [{"op": "quarantine", "path": "/m/a/1.flac", "kept": "/m/b/1.flac"},
                 {"op": "repoint", "source": "/m/b/1.flac", "target": "/m/c/1.flac"}]
        self.assertTrue(ac._kept_copy_is_dropped(steps))
        self.assertFalse(ac._kept_copy_is_dropped(steps[:1]))


@needs_pinned_fs
class QuarantineKeepCrossTests(Library_):
    def test_two_entries_naming_each_other_as_kept_are_refused(self):
        a = self.p(f"2 Chainz feat. Ye ({CHAINZ})", f"Untracked (2019) {{{rg(4)}}}", "01.flac")
        b = self.p(f"2 Chainz ({CHAINZ})", f"It's a Vibe (2017) {{{rg(1)}}}", "01 - Vibe.flac")
        files = [{"path": a, "sha256": sha(a), "keep_path": b, "keep_sha256": sha(b)},
                 {"path": b, "sha256": sha(b), "keep_path": a, "keep_sha256": sha(a)}]
        with self.assertRaises(BeetsAdapterError):
            self.adapter.untracked_quarantine(files, idempotency_key="s1-cross")
        self.assertTrue(os.path.isfile(a) and os.path.isfile(b))


class ApprovedWedgeTests(Library_):
    """QA F1 on #1007: an approved batch that never started must not stay Approved."""

    def test_snapshot_failure_returns_the_batch_to_preview(self):
        op = self.preview(artist_mbid=CHAINZ)["batches"][0]["operation_id"]
        kw = self.kw()
        kw["lidarr_snapshot"] = lambda m, **k: {"ok": False, "outcome": "unavailable"}
        res = ac.apply_batch(op, **kw)
        self.assertEqual((res["code"], res["mutated"]), ("snapshot_failed", False))
        self.assertEqual(self.store.get(op)["status"], "Preview")
        self.assertEqual(self.store.get(op)["metadata"]["batch_state"], {})
        again = self.preview(artist_mbid=CHAINZ)
        self.assertEqual(len(again["batches"]), 1)  # not batch_in_flight
        self.assertNotIn(ac.BATCH_IN_FLIGHT, {u["reason"] for u in again["unresolved"]})
        self.assertEqual(again["report"]["superseded"], [op])

    def test_sweep_returns_an_unstarted_approved_batch_to_preview(self):
        op = self.preview(artist_mbid=CHAINZ)["batches"][0]["operation_id"]
        self.store.transition(op, "Preview", "Approved", metadata={"batch_state": {"phase": "snapshotted"}})
        recovery.sweep(adapter=self.adapter, store=self.store, before=10 ** 12)
        tx = self.store.get(op)
        self.assertEqual(tx["status"], "Preview")
        self.assertEqual(tx["metadata"]["batch_state"], {})  # stale snapshots are not reused
        self.assertEqual(len(self.preview(artist_mbid=CHAINZ)["batches"]), 1)

    def test_sweep_leaves_live_or_started_approved_batches_alone(self):
        op = self.preview(artist_mbid=CHAINZ)["batches"][0]["operation_id"]
        self.store.transition(op, "Preview", "Approved")
        recovery.sweep(adapter=self.adapter, store=self.store, before=0)  # written after process start: live
        self.assertEqual(self.store.get(op)["status"], "Approved")
        self.store.update(op, metadata={"done": [0]})
        recovery.sweep(adapter=self.adapter, store=self.store, before=10 ** 12)
        self.assertEqual(self.store.get(op)["status"], "Approved")

    def test_in_flight_review_entry_names_the_transaction_and_what_to_do(self):
        op = self.preview(artist_mbid=CHAINZ)["batches"][0]["operation_id"]
        self.store.transition(op, "Preview", "Running")
        self.preview(artist_mbid=CHAINZ)
        rows = [e for e in ac.load_review() if e["reason"] == ac.BATCH_IN_FLIGHT]
        self.assertTrue(rows)
        self.assertTrue(all(e["operation_id"] == op for e in rows))
        self.assertIn("Recovery Required", rows[0]["next_step"])


class ReviewListTests(Library_):
    """Unresolved folders persist in a deduped, read-only review list."""

    def rows(self):
        return ac.load_review()

    def test_full_run_records_scoped_run_replaces_only_its_mbid(self):
        self.preview()
        first = self.rows()
        self.assertTrue(first)
        keys = [(e["path"], e["reason"]) for e in first]
        self.assertEqual(len(keys), len(set(keys)))  # deduped
        for e in first:
            self.assertTrue(e["reason_text"] and e["next_step"])
            self.assertLessEqual(e["first_seen"], e["last_seen"])
        chainz = [e for e in first if CHAINZ in e["artist_mbids"]]
        others = [e for e in first if CHAINZ not in e["artist_mbids"]]
        self.assertTrue(chainz and others)
        self.assertIn(ac.NO_FOLDER_MBID, {e["reason"] for e in others})  # the folder without an MBID
        # A scoped rerun keeps first_seen and leaves other artists' entries alone.
        with mock.patch.object(ac.time, "time", return_value=4_000_000_000):
            self.preview(artist_mbid=CHAINZ)
        again = self.rows()
        self.assertEqual([e for e in again if CHAINZ not in e["artist_mbids"]], others)
        for old, new in zip(sorted(chainz, key=lambda e: e["path"] + e["reason"]),
                            sorted([e for e in again if CHAINZ in e["artist_mbids"]],
                                   key=lambda e: e["path"] + e["reason"])):
            self.assertEqual(old["first_seen"], new["first_seen"])
        # A full run rewrites the list: a fixed folder drops out.
        shutil.rmtree(self.p("tpain"))
        self.preview()
        self.assertNotIn(ac.NO_FOLDER_MBID, {e["reason"] for e in self.rows()})

    def test_dedupe_and_atomic_write(self):
        path = os.path.join(self.td, "r.json")
        row = {"path": self.p(f"Joe ({JOE1})", "A"), "reason": ac.SYMLINK, "detail": {}}
        self.assertEqual(ac.record_review(self.music, [row, dict(row)], path=path), "saved")
        self.assertEqual(len(ac.load_review(path)), 1)
        self.assertEqual(ac.load_review(path)[0]["artist_mbids"], [JOE1])
        with mock.patch("backend.json_state.os.replace", side_effect=OSError("disk full")):
            self.assertEqual(ac.record_review(self.music, [], path=path), "write_failed")
        self.assertEqual(len(ac.load_review(path)), 1)  # the old list is intact
        self.assertEqual([n for n in os.listdir(self.td) if n.startswith("r.json")], ["r.json"])

    def test_unwritable_data_dir_degrades_without_crashing(self):
        blocker = os.path.join(self.td, "not_a_dir")
        with open(blocker, "w") as f:
            f.write("x")
        with mock.patch.object(ac, "review_path", return_value=os.path.join(blocker, "review.json")):
            res = self.preview(artist_mbid=CHAINZ)
            self.assertEqual(res["report"]["review_list"], "write_failed")
            self.assertEqual(ac.load_review(), [])
        with mock.patch.object(ac, "review_path", return_value=None):
            self.assertEqual(self.preview(artist_mbid=CHAINZ)["report"]["review_list"], "unavailable")


if __name__ == "__main__":
    unittest.main()
