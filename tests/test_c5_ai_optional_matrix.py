"""Community C5: matching and import never need an AI provider.

Every surface that can use AI runs under seven AI configurations. The AI
provider is faked one level below ``provider_boundary`` (``urlopen``), so the
boundary's own classification and health records are real. MusicBrainz and
AcoustID are synthetic stubs that record whether they were asked.

Per surface the contract is: MusicBrainz/AcoustID evidence is still gathered
and used, an AI failure never fails the operation, and the reason reads as
"AI unavailable: <plain reason>" instead of an error. Synthetic data only.
"""
import io
import json
import os
import types
import unittest
import urllib.error
from unittest import mock

import app as app_module
import routes_library
from backend import ai_service as ai
from backend import import_review_service, item_ai_suggest_service, recovery_carrier
from backend import matching_service as ms
from backend import provider_boundary as pb
from tests import test_import_batch_phase_b as phase_b

REL = "33333333-3333-3333-3333-333333333333"
RG = "44444444-4444-4444-4444-444444444444"
REC = "11111111-1111-1111-1111-111111111111"
_CSRF = {"X-Requested-With": "XMLHttpRequest"}
_PLACEHOLDER = "sk-test-placeholder-not-a-real-key"
_AI_ENV = ("OPENAI_API_KEY", "OPENROUTER_API_KEY", "AI_API_KEY", "AI_BASE_URL", "AI_MODEL")

# name -> (environment, what the fake AI endpoint does: "ok" or an exception)
CONFIGS = {
    "no_key": ({}, None),
    # There is no AI switch: AI is off when no key is set, even with a provider URL and model chosen.
    "disabled": ({"AI_BASE_URL": "https://api.openai.com/v1", "AI_MODEL": "gpt-4o"}, None),
    "valid": ({"OPENAI_API_KEY": _PLACEHOLDER}, "ok"),
    "invalid_key_401": ({"OPENAI_API_KEY": _PLACEHOLDER},
                        urllib.error.HTTPError("https://api.openai.com", 401, "Unauthorized", {}, None)),
    "unavailable": ({"OPENAI_API_KEY": _PLACEHOLDER}, urllib.error.URLError("connection refused")),
    "timeout": ({"OPENAI_API_KEY": _PLACEHOLDER}, TimeoutError("timed out")),
    "rate_limited_429": ({"OPENAI_API_KEY": _PLACEHOLDER},
                         urllib.error.HTTPError("https://api.openai.com", 429, "Too Many Requests", {}, None)),
}
# The plain reason each failing configuration must report.
REASONS = {
    "no_key": "OPENAI_API_KEY not configured",
    "disabled": "OPENAI_API_KEY not configured",
    "invalid_key_401": "rejected the API key",
    "unavailable": "unreachable",
    "timeout": "timed out",
    "rate_limited_429": "rate-limited",
}
ASKS_AI = {"valid", "invalid_key_401", "unavailable", "timeout", "rate_limited_429"}


class FakeAi:
    """``urllib.request.urlopen`` for the AI endpoint only; any other URL is
    a test bug (every other provider is stubbed above the network)."""

    def __init__(self, behaviour, reply):
        self.behaviour, self.reply, self.calls = behaviour, reply, []

    def __call__(self, request, timeout=None):
        url = getattr(request, "full_url", str(request))
        if not url.endswith("/chat/completions"):
            raise AssertionError(f"unexpected network call: {url}")
        self.calls.append(json.loads(request.data))
        if isinstance(self.behaviour, BaseException):
            raise self.behaviour
        body = {"choices": [{"message": {"content": json.dumps(self.reply)}}]}
        return io.BytesIO(json.dumps(body).encode())


def ai_config(test, name, reply):
    """Enter config ``name``: its environment plus the fake AI endpoint."""
    env, behaviour = CONFIGS[name]
    fake = FakeAi(behaviour, reply)
    test.enterContext(mock.patch.dict(os.environ, {**{k: "" for k in _AI_ENV}, **env}))
    test.enterContext(mock.patch("urllib.request.urlopen", fake))
    pb.reset_provider_health()
    test.addCleanup(pb.reset_provider_health)
    return fake


def _cand(score=100):
    return {"mb_albumid": REL, "mb_releasegroupid": RG,
            "mb_releasegroupurl": f"https://musicbrainz.org/release-group/{RG}",
            "release_group_primary_type": "Album", "album": "Album", "artist": "Artist",
            "year": "2012", "score": score, "tracks": 2, "country": "US", "label": ""}


_RELEASE_REPLY = {"candidate_index": 0, "album": "Album", "albumartist": "Artist", "year": 2012,
                  "label": "", "country": "US", "confidence": "high", "reason": "AI ranked candidate 0"}
_NO_ACOUSTID = pb.ProviderResult("acoustid", pb.ProviderOutcome.NOT_CONFIGURED)


def setUpModule():
    phase_b.setUpModule()  # binds phase_b.ai for the batch harness


class _Matrix(unittest.TestCase):
    def assert_degrades(self, name, fake, *, ai_available, reason):
        """The shared contract: AI asked only when usable, never fatal."""
        self.assertEqual(len(fake.calls), 1 if name in ASKS_AI else 0, "AI request count")
        self.assertEqual(ai_available, name == "valid")
        if name != "valid":
            self.assertIn(REASONS[name], reason)

    def _release_patches(self, search):
        return [
            mock.patch.object(ai, "_album_preflight_folder", return_value=""),
            mock.patch.object(ai, "_acoustid_multi_file", return_value={}),
            mock.patch.object(ai, "_acoustid_lookup_cached_outcome", return_value=_NO_ACOUSTID),
            mock.patch.object(ai, "_mb_release_search", search),
            mock.patch.object(ai, "_mb_release_search_by_folder_tracks", return_value=[]),
            mock.patch.object(ai, "_discogs_release_fallback_candidate", return_value={}),
            mock.patch.object(ai, "_score_mb_release_candidate", return_value={"total": 0.9}),
            mock.patch.object(ai, "_run_ai_release_preflight", return_value={"ok": True}),
            mock.patch.object(ai, "_apply_ai_preflight_to_suggestion"),
            mock.patch.object(ai, "_ai_match_evidence_packet", return_value={}),
            mock.patch.object(recovery_carrier, "load_for_folder", return_value=None),
        ]

    def enter(self, patches):
        for p in patches:
            self.enterContext(p)


class AlbumMatchingTests(_Matrix):
    """Find Match on a library album (/api/albums/<id>/ai-suggest)."""

    def test_every_ai_config(self):
        for name in CONFIGS:
            with self.subTest(name):
                fake = ai_config(self, name, _RELEASE_REPLY)
                search = mock.Mock(return_value=[_cand()])
                self.enter(self._release_patches(search))
                album = types.SimpleNamespace(id=5, album="Album", albumartist="Artist", year=2012,
                                              items=lambda: [])
                res = ai._ai_suggest_album_internal(album, [])
                sug = res["suggestion"]
                self.assertTrue(res["ok"])
                search.assert_called()  # MusicBrainz is always asked
                self.assertEqual((sug["mb_albumid"], sug["mb_valid"]), (REL, True))
                self.assert_degrades(name, fake, ai_available=sug["ai_available"],
                                     reason=sug["ai_unavailable_reason"])
                if name != "valid":
                    self.assertIn("Matched using MusicBrainz and AcoustID (AI unavailable:", sug["reason"])


class FolderImportTests(_Matrix):
    """Find Match on a staged download folder (/api/folders/ai-suggest)."""

    def test_every_ai_config(self):
        for name in CONFIGS:
            with self.subTest(name):
                fake = ai_config(self, name, _RELEASE_REPLY)
                search = mock.Mock(return_value=[_cand()])
                src = mock.MagicMock()
                src.is_dir.return_value = True
                src.iterdir.return_value = []
                self.enter(self._release_patches(search) + [
                    mock.patch.object(ai, "_build_folder_evidence", return_value={
                        "audio_files": [], "folder_track_count": 2, "nested_audio_count": 0,
                        "guessed_artist": "Artist", "guessed_artist_mbid": "", "guessed_album": "Album",
                        "guessed_year": "2012", "track_lines": [], "filenames": []}),
                    mock.patch.object(ai, "_resolve_import_review_source_path", return_value=(src, None)),
                    mock.patch.object(ai, "_import_review_folder_signature", return_value=""),
                ])
                res = ai._ai_suggest_folder_internal("/downloads/Artist - Album")
                sug = res["suggestion"]
                self.assertTrue(res["ok"])
                search.assert_called()
                self.assertEqual((sug["mb_albumid"], sug["mb_valid"]), (REL, True))
                self.assert_degrades(name, fake, ai_available=sug["ai_available"],
                                     reason=sug["ai_unavailable_reason"])


class TrackMatchingTests(_Matrix):
    """Find Match on one track (/api/items/<id>/ai-suggest)."""

    def test_every_ai_config(self):
        cand = {"mb_trackid": REC, "title": "Song", "artist": "Artist", "album": "Album",
                "mb_albumid": REL, "year": "2012", "score": 95, "source": "mb", "country": "US"}
        item = types.SimpleNamespace(
            title="Song", artist="Artist", album="Album", albumartist="Artist", year="2012", genre="",
            track=1, label="", mb_trackid="", mb_albumid="", mb_releasegroupid="",
            path=b"/music/a/01 - Song.flac", length=200.0)
        reply = {"title": "Song", "mb_trackid": REC, "confidence": "high", "reason": "AI ranked"}
        for name in CONFIGS:
            with self.subTest(name):
                fake = ai_config(self, name, reply)
                search = mock.Mock(return_value=[dict(cand)])
                acoustid = mock.Mock(return_value=_NO_ACOUSTID)
                self.enter([mock.patch.multiple(
                    item_ai_suggest_service,
                    _item_ai_abs_path=mock.Mock(return_value="/music/a/01 - Song.flac"),
                    _acoustid_lookup_cached_outcome=acoustid,
                    _mb_recording_search=search,
                    _discogs_track_search=mock.Mock(return_value=[]),
                    _fetch_mb_recording_details=mock.Mock(return_value={}),
                    _track_ai_evidence_packet=mock.Mock(return_value={}),
                )])
                body = item_ai_suggest_service.suggest_for_item(item, 7)
                self.assertTrue(body["ok"], body)
                search.assert_called()
                acoustid.assert_called()
                s = body["suggestions"]
                self.assertEqual(s["mb_trackid"], REC)
                self.assertEqual(s["ai_status"]["contributed"], name == "valid")
                self.assert_degrades(name, fake, ai_available=s["ai_status"]["contributed"],
                                     reason=s["reason"])


class MissingIdsSuggestionJobTests(_Matrix):
    """The Missing IDs suggestion job (POST /api/albums/batch-ai-suggest).
    Before C5 it refused with HTTP 400 when no AI key was set, although every
    suggestion comes from MusicBrainz and AcoustID."""

    def test_every_ai_config(self):
        for name in CONFIGS:
            with self.subTest(name):
                fake = ai_config(self, name, _RELEASE_REPLY)
                search = mock.Mock(return_value=[_cand()])
                saved, logs = [], []

                def run_now(fn, **_kw):
                    log = []
                    fn(log)
                    logs.extend(log)
                    return mock.Mock(job_id="j")
                self.enter(self._release_patches(search) + [
                    mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_DISABLED": "1"}),
                    mock.patch.object(routes_library.composite_workflows, "get_unmatched_review_items",
                                      return_value={"albums": [{"id": 1, "mb_albumid": ""}], "singletons": []}),
                    mock.patch.object(routes_library, "_load_album_mb_suggestions", return_value={}),
                    mock.patch.object(routes_library.lib, "get_album", side_effect=lambda aid: types.SimpleNamespace(
                        id=aid, album="Album", albumartist="Artist", year=2012, items=lambda: [])),
                    mock.patch.object(routes_library, "_get_ai_batch_store", return_value=mock.Mock(
                        save_suggestions_cache=lambda r: saved.append(dict(r)))),
                    mock.patch.object(routes_library.jobs, "start_python", side_effect=run_now),
                ])
                resp = app_module.app.test_client().post("/api/albums/batch-ai-suggest", json={}, headers=_CSRF)
                self.assertEqual(resp.status_code, 200, resp.get_json())
                self.assertTrue(resp.get_json()["ok"])
                search.assert_called()
                self.assertEqual(saved[-1]["1"]["mb_albumid"], REL)
                self.assertEqual(len(fake.calls), 1 if name in ASKS_AI else 0)
                self.assertEqual(any("AI suggestions unavailable" in line for line in logs),
                                 name in {"no_key", "disabled"}, logs)


class ReviewQueueTests(_Matrix):
    """Review's AI banner reads the boundary's health and says AI is never
    needed to decide an item."""

    EXPECTED = {"no_key": "not_configured", "disabled": "not_configured", "valid": "available",
                "invalid_key_401": "rejected", "unavailable": "unavailable", "timeout": "unavailable",
                "rate_limited_429": "unavailable"}

    def test_every_ai_config(self):
        for name in CONFIGS:
            with self.subTest(name):
                ai_config(self, name, _RELEASE_REPLY)
                self.enter(self._release_patches(mock.Mock(return_value=[_cand()])))
                album = types.SimpleNamespace(id=5, album="Album", albumartist="Artist", year=2012,
                                              items=lambda: [])
                ai._ai_suggest_album_internal(album, [])  # one real attempt feeds the health record
                state = import_review_service.review_ai_availability()
                self.assertEqual(state["code"], self.EXPECTED[name])
                if name != "valid":
                    self.assertIn("AI is optional and never required", state["next_step"])


class CleanAlbumTracksTests(_Matrix):
    """Clean album tracks scan (Clean All / Library cleanup), AI review on."""

    def test_every_ai_config(self):
        tracks = [{"title": "First Song", "track": 1, "disc": 1, "mb_trackid": REC, "length": 200},
                  {"title": "Second Song", "track": 2, "disc": 1, "mb_trackid": RG, "length": 200}]
        rows = [{"id": 1, "title": "First Song", "track": 1, "disc": 1, "path": "/music/a/01.flac",
                 "mb_trackid": "", "length": 200},
                {"id": 2, "title": "Seco Song Extra Words", "track": 3, "disc": 1, "path": "/music/a/02.flac",
                 "mb_trackid": "", "length": 200}]
        reply = {"decisions": [{"id": 2, "action": "keep", "confidence": "high", "reason": "same song",
                                "matched_track": "1.02"}]}
        for name in CONFIGS:
            with self.subTest(name):
                fake = ai_config(self, name, reply)
                tracklist = mock.Mock(return_value={"ok": True, "tracks": tracks})
                self.enter([
                    mock.patch.object(ms, "_fetch_mb_release_tracklist", tracklist),
                    mock.patch.object(ms.composite_workflows, "find_all_items_by_album_id", return_value=rows),
                ])
                log = []
                res = ms._scan_album_track_integrity(
                    {"id": 9, "album": "Album", "albumartist": "Artist", "mb_albumid": REL},
                    use_ai=True, use_fingerprint=False, fingerprint_limit=80, log=log)
                tracklist.assert_called()
                self.assertEqual(len(fake.calls), 1 if name in ASKS_AI else 0)
                if name == "valid":
                    self.assertIsNone(res)  # AI kept the fuzzy track: nothing to review
                    continue
                self.assertEqual([r["id"] for r in res["review_candidates"]], [2])
                self.assertEqual(res["remove_candidates"], [])
                self.assertIn(res["ai_status"]["status"], {"skipped", "error"})


class BatchImportTests(phase_b._Batch):
    """Import All (#288): the batch never calls AI, under any AI config. The
    phase-B harness already fails on any provider call or AI suggestion."""

    def test_every_ai_config(self):
        for name in CONFIGS:
            with self.subTest(name):
                fake = ai_config(self, name, {})
                with mock.patch.object(phase_b.ai, "_ai_api_key", ms._ai_api_key):
                    out, folders = self.run_batch()
                self.assertEqual(out["status"], "completed", self.log)
                self.assertEqual({f["status"] for f in folders.values()}, {"imported"})
                self.assertEqual(fake.calls, [])
                self.assertEqual(out["ai_configured"], name not in {"no_key", "disabled"})


class SetupLabelsTests(unittest.TestCase):
    """Setup marks AI optional and never makes it a readiness blocker."""

    def test_ai_is_optional_in_status_and_settings(self):
        import routes_setup
        for name in CONFIGS:
            with self.subTest(name):
                ai_config(self, name, {})
                with mock.patch.object(routes_setup, "_beets_plugin_diagnostics", return_value={}):
                    payload = routes_setup._build_setup_status_payload()
                entry = payload["integrations"]["ai"]
                self.assertFalse(entry["required"])
                self.assertTrue(entry["note"].startswith("Optional"), entry["note"])
                for reason in payload["blocking_reasons"]:
                    self.assertNotRegex(reason, r"\bAI\b|OPENAI|OPENROUTER")
        for key in ("OPENAI_API_KEY", "OPENROUTER_API_KEY", "AI_API_KEY", "AI_MODEL"):
            self.assertTrue(routes_setup._SETTING_METADATA[key]["description"].startswith("Optional."), key)


if __name__ == "__main__":
    unittest.main()
