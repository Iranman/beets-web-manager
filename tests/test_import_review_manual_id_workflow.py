"""Regression checks for Import Review refresh and manual-MBID UX.

The backend manual-ID tests exercise the real Flask route with external
MusicBrainz/preflight calls mocked at the boundary. Frontend assertions remain
structural because this repository does not include a React component runner.
"""
import importlib
import os
import sys
import tempfile
import unittest
import unittest.mock as mock
from pathlib import Path
try:  # ARCH-001: app.py module family (works under discovery and tests.<module> runs)
    from _app_ast_cache import app_family_source  # noqa: E402
except ImportError:  # pragma: no cover
    from tests._app_ast_cache import app_family_source  # noqa: E402
try:  # ARCH-001: patch app.py and the modules extracted from it
    from _app_family import patch_app_family  # noqa: E402
except ImportError:  # pragma: no cover
    from tests._app_family import patch_app_family  # noqa: E402


ROOT = Path(__file__).resolve().parents[1]
APP_SOURCE = app_family_source()
CLIENT_SOURCE = (ROOT / "frontend" / "src" / "api" / "client.ts").read_text(encoding="utf-8")
TYPES_SOURCE = (ROOT / "frontend" / "src" / "api" / "types.ts").read_text(encoding="utf-8")
IMPORT_REVIEW_SOURCE = (
    ROOT / "frontend" / "src" / "features" / "importReview" / "ImportReviewPage.tsx"
).read_text(encoding="utf-8")

RGID = "11111111-1111-1111-1111-111111111111"
RELEASE_ID = "22222222-2222-2222-2222-222222222222"
ALT_RELEASE_ID = "33333333-3333-3333-3333-333333333333"
RECORDING_ID = "44444444-4444-4444-4444-444444444444"
SENSITIVE_EXCEPTION_TEXT = '/database/internal/path token=super-secret-key Traceback... File "secret.py", line 7'



def _comparison(release_id: str = RELEASE_ID, rgid: str = RGID) -> dict:
    return {
        "ok": True,
        "selected_release_group_id": rgid,
        "mb_releasegroupid": rgid,
        "representative_release_id": release_id,
        "mb_albumid": release_id,
        "identity_validated": True,
        "mb_track_count": 1,
        "local_track_count": 1,
        "matched_count": 1,
        "extra_count": 0,
        "comparison": [{"status": "matched", "local_title": "Song", "mb_title": "Song"}],
        "preflight": {"ok": True, "matches": 1, "expected": 1, "audio_count": 1, "match_ratio": 1.0, "source_match_ratio": 1.0},
    }


def _tracklist(release_id: str = RELEASE_ID, rgid: str = RGID) -> dict:
    return {
        "ok": True,
        "release_group": rgid,
        "mb_albumid": release_id,
        "release_title": "Manual Album",
        "release_artist": "Manual Artist",
        "tracks": [{"title": "Song", "position": 1, "length": 180000}],
    }


def _load_app_for_manual_id_tests():
    tmp = tempfile.TemporaryDirectory()
    env = {
        "BEETSDIR": str(Path(tmp.name) / "config"),
        "BEETS_LIBRARY": str(Path(tmp.name) / "config" / "musiclibrary.blb"),
        "AI_BATCH_STATE_DIR": str(Path(tmp.name) / "ai_batch_jobs"),
        "METADATA_CACHE_DIR": str(Path(tmp.name) / "cache"),
        "BEETS_TRANSACTION_DIR": str(Path(tmp.name) / "transactions"),
        "BEETS_WEB_AUTH_DISABLED": "1",
    }
    Path(env["BEETSDIR"]).mkdir(parents=True, exist_ok=True)
    for key in ("OPENAI_API_KEY", "OPENROUTER_API_KEY", "AI_API_KEY"):
        env[key] = ""
    patcher = mock.patch.dict(os.environ, env, clear=False)
    patcher.start()
    sys.path.insert(0, str(ROOT))
    orig_app = sys.modules.get("app")
    sys.modules.pop("app", None)
    app_module = importlib.import_module("app")
    app_module.app.config.update(TESTING=True)
    return tmp, patcher, app_module, orig_app


def _section(source: str, start: str, end: str) -> str:
    start_idx = source.index(start)
    end_idx = source.index(end, start_idx)
    return source[start_idx:end_idx]


class ImportReviewRefreshUxTests(unittest.TestCase):
    def test_queue_polling_no_longer_replaces_visible_state(self):
        self.assertNotIn("if (!document.hidden) void loadQueue(true);", IMPORT_REVIEW_SOURCE)
        self.assertIn("setQueueUpdatesAvailable(true)", IMPORT_REVIEW_SOURCE)
        self.assertIn("Review queue updates are available.", IMPORT_REVIEW_SOURCE)
        self.assertIn(">Load updates</Button>", IMPORT_REVIEW_SOURCE)

    def test_background_check_does_not_apply_queue_payload(self):
        effect = _section(
            IMPORT_REVIEW_SOURCE,
            "const id = window.setInterval(() => {",
            "return () => window.clearInterval(id);",
        )
        self.assertIn("void fetchPage()", effect)
        self.assertIn("reviewQueueSnapshot(response.items, response.counts)", effect)
        self.assertIn("setQueueUpdatesAvailable(true)", effect)
        self.assertNotIn("setItems(", effect)
        self.assertNotIn("setMbids(", effect)
        self.assertNotIn("loadQueue(", effect)
        self.assertIn("isEditableTarget(document.activeElement)", effect)
        self.assertIn("confirmIntent", effect)

    def test_active_item_is_restored_by_review_item_id(self):
        self.assertIn("const [activeItemId, setActiveItemId] = useState('')", IMPORT_REVIEW_SOURCE)
        self.assertIn("visibleItems.findIndex((item) => item.id === activeItemId)", IMPORT_REVIEW_SOURCE)
        self.assertIn("setActiveItemId(visibleItems[clamped]?.id || '')", IMPORT_REVIEW_SOURCE)
        self.assertIn("const activeItem = activeIndex >= 0 ? visibleItems[activeIndex] ?? null : null", IMPORT_REVIEW_SOURCE)

    def test_per_item_state_survives_nonremoving_refresh(self):
        load_queue = _section(IMPORT_REVIEW_SOURCE, "const loadQueue = useCallback(", "useEffect(() => {")
        self.assertIn("for (const id of Object.keys(next)) if (!liveIds.has(id)) delete next[id]", load_queue)
        self.assertIn("setManualValidations((current) => {", load_queue)
        self.assertIn("function hasUnsavedManualId", IMPORT_REVIEW_SOURCE)
        self.assertIn("function reviewInteractionIsExpanded", IMPORT_REVIEW_SOURCE)
        selected_block = _section(load_queue, "setSelectedMatches((current) => {", "setTargetPreviews((current) => {")
        self.assertNotIn("for (const id of changedIds) delete next[id]", selected_block)
        mbid_block = _section(load_queue, "setMbids((current) => {", "    } catch (err) {")
        self.assertNotIn("for (const id of changedIds) delete next[id]", mbid_block)
        self.assertIn("for (const id of changedIds) delete targetPreviewKeysRef.current[id]", load_queue)


class ImportReviewManualIdBackendTests(unittest.TestCase):
    def test_manual_validation_route_and_parser_exist(self):
        self.assertIn('@app.post("/api/import-review/manual-id/validate")', APP_SOURCE)
        self.assertIn("def _parse_manual_musicbrainz_identifier", APP_SOURCE)
        self.assertIn("release-group|release|recording", APP_SOURCE)
        self.assertIn("This is not a valid MusicBrainz UUID or URL.", APP_SOURCE)
        self.assertIn("uuid_match = re.fullmatch(", APP_SOURCE)

    def test_album_manual_ids_use_backend_musicbrainz_validation(self):
        fn = _section(APP_SOURCE, "def _manual_review_validate_album_identifier", "def _manual_review_validate_recording_identifier")
        self.assertIn("_fetch_mb_release_tracklist(mbid, log)", fn)
        self.assertIn("_mb_release_group_candidates(release_group_id, log)", fn)
        self.assertIn("_resolve_release_group_to_release(", fn)
        self.assertIn("_candidate_track_comparison_payload(", fn)
        self.assertIn("_import_review_build_revalidated_match(", fn)
        self.assertIn("_manual_review_wrong_type_response(\"album\", \"Recording\")", fn)

    def test_recording_manual_ids_use_backend_recording_evidence(self):
        fn = _section(APP_SOURCE, "def _manual_review_validate_recording_identifier", '@app.post("/api/import-review/manual-id/validate")')
        self.assertIn("_fetch_mb_recording_details(mbid)", fn)
        self.assertIn("_enrich_track_ai_candidate(current, candidate, details)", fn)
        self.assertIn("_compact_track_ai_candidate(candidate)", fn)
        self.assertIn("selected_recording_candidate", fn)
        self.assertIn("recording_candidates", fn)

    def test_manual_match_reuses_review_selected_match_contract(self):
        fn = _section(APP_SOURCE, "def _manual_review_validate_album_identifier", "def _manual_review_validate_recording_identifier")
        self.assertIn("_import_review_revalidation_preflight(comparison, acoustic_preflight)", fn)
        self.assertIn("_import_review_build_revalidated_match(", fn)
        self.assertIn("selected_match[\"source\"] = \"manual\"", fn)
        self.assertNotIn("_manual_review_selected_match_from_comparison", APP_SOURCE)

        builder = _section(APP_SOURCE, "def _import_review_build_revalidated_match", "def _update_pending_review_revalidation")
        for field in (
            '"release_group_id"',
            '"representative_release_id"',
            '"track_mapping"',
            '"preflight_status"',
            '"preflight_reason"',
            '"identity_validated"',
            '"is_importable"',
            '"confidence_score"',
            '"confidence_level"',
            '"auto_fix_eligible"',
            '"source"',
        ):
            self.assertIn(field, builder)


class ImportReviewManualIdFrontendTests(unittest.TestCase):
    def test_client_and_types_expose_manual_validation_endpoint(self):
        self.assertIn("export interface ImportReviewManualIdPayload", TYPES_SOURCE)
        self.assertIn("export interface ImportReviewManualIdResponse", TYPES_SOURCE)
        self.assertIn("validateManualMusicBrainzId", CLIENT_SOURCE)
        self.assertIn("'/api/import-review/manual-id/validate'", CLIENT_SOURCE)

    def test_manual_id_controls_and_shortcut_are_present(self):
        self.assertIn("Enter MusicBrainz ID", IMPORT_REVIEW_SOURCE)
        self.assertIn("MusicBrainz Release or Release Group ID/URL", IMPORT_REVIEW_SOURCE)
        self.assertIn("MusicBrainz Recording ID or URL", IMPORT_REVIEW_SOURCE)
        self.assertIn("Validate ID", IMPORT_REVIEW_SOURCE)
        self.assertIn("Clear Manual ID", IMPORT_REVIEW_SOURCE)
        self.assertIn("Open in MusicBrainz", IMPORT_REVIEW_SOURCE)
        self.assertIn("Use This Release", IMPORT_REVIEW_SOURCE)
        self.assertIn("Choose Another Release", IMPORT_REVIEW_SOURCE)
        shortcut_pos = IMPORT_REVIEW_SOURCE.index("if (e.key.toLowerCase() === 'i')")
        start = IMPORT_REVIEW_SOURCE.rindex("const handler = (e: KeyboardEvent) => {", 0, shortcut_pos)
        end = IMPORT_REVIEW_SOURCE.index("window.addEventListener('keydown', handler);", shortcut_pos)
        keyboard = IMPORT_REVIEW_SOURCE[start:end]
        # REV-15: shortcuts ignore Ctrl/Meta/Alt chords (not Shift/AltGr) and are not bound while inactive.
        self.assertIn("if (confirmIntent || isEditableTarget(e.target) || isCommandChord(e)) return;", keyboard)
        self.assertIn("if (!active) return;", IMPORT_REVIEW_SOURCE[start - 200:start])
        self.assertIn("if (e.key.toLowerCase() === 'i')", keyboard)
        self.assertIn("handleFocusManualEntry()", keyboard)

    def test_manual_validation_updates_backend_owned_selected_match(self):
        handler = _section(IMPORT_REVIEW_SOURCE, "const handleValidateManualId = useCallback(", "}, [activeItem, mbids, staleInput, validateManualId]);")
        # A late answer for text the user has typed past is dropped (PR #891 E2).
        self.assertIn("await validateManualId(activeItem, value, staleInput(activeItem.id, value));", handler)
        fn = _section(IMPORT_REVIEW_SOURCE, "const validateManualId = useCallback(", "const startApply = useCallback(")
        self.assertIn("validateManualMusicBrainzId({", fn)
        self.assertIn("musicbrainz_id: value", fn)
        self.assertIn("target_kind: item.target_kind", fn)
        self.assertIn("setSelectedMatches((current) => ({ ...current, [item.id]: match }))", fn)
        self.assertIn("setMbids((current) => ({ ...current, [item.id]: match.release_group_id", fn)
        self.assertIn("selected_recording_candidate", fn)
        self.assertIn("recording_candidates", fn)

    def test_manual_match_flows_to_target_preview_and_apply(self):
        self.assertNotIn("if (!selectedMatch || selectedMatch.source === 'manual') return '';", IMPORT_REVIEW_SOURCE)
        self.assertNotIn("if (!importLike || !selectedMatch || selectedMatch.source === 'manual') return '';", IMPORT_REVIEW_SOURCE)
        self.assertNotIn("if (!selectedMatch || selectedMatch.source === 'manual') return false", IMPORT_REVIEW_SOURCE)
        self.assertNotIn("selectedMatch && selectedMatch.source !== 'manual'", IMPORT_REVIEW_SOURCE)
        preview_effect = _section(IMPORT_REVIEW_SOURCE, "// Target path preview", "// Find Match is never started by viewing")
        self.assertIn("if (!selectedMatch) return;", preview_effect)
        self.assertIn("previewImportTarget({", preview_effect)
        # One function builds the request; the dialog and runApply both use it (PR #891 F-R3).
        submission = _section(IMPORT_REVIEW_SOURCE, "export function applySubmission(", "export function confirmImportSubmission(")
        self.assertIn("mb_albumid: representativeId", submission)
        self.assertIn("mb_releasegroupid: releaseGroupId || undefined", submission)
        self.assertIn("track_mapping: sm?.track_mapping", submission)
        self.assertIn("request: { kind: 'attach_recording', itemId: item.item_id, recordingId: representativeId }", submission)
        run_apply = _section(IMPORT_REVIEW_SOURCE, "const runApply = useCallback(", "const requestDismiss = useCallback(")
        self.assertIn("const submission = applySubmission(item, snapshot);", run_apply)
        self.assertIn("await sendSubmission(request)", run_apply)



class ImportReviewMatchingSafetyUiTests(unittest.TestCase):
    def test_api_types_include_backend_matching_safety_contract(self):
        for field in (
            "ai_available?: boolean",
            "ai_unavailable_reason?: string",
            "matching_method?: string",
            "warnings?: string[]",
            "action_eligibility?: unknown",
            "eligibility_reason?: string",
            "matching_contract?: Record<string, unknown>",
            "fingerprint_conflicts?: string[]",
            "recording_id_conflicts?: string[]",
            "title_mismatch_warnings?: string[]",
            "required_review?: boolean",
            "selected_match?: ImportReviewSelectedMatch",
        ):
            self.assertIn(field, TYPES_SOURCE)

    def test_review_page_displays_backend_safety_without_recomputing_authority(self):
        self.assertIn("function MatchingSafetyPanel", IMPORT_REVIEW_SOURCE)
        self.assertIn("data-import-review-matching-safety", IMPORT_REVIEW_SOURCE)
        for label in (
            "Backend matching safety",
            "Matching source",
            "AI availability",
            "Eligibility decision",
            "Eligibility reason",
            "Required review",
            "AcoustID corroboration",
            "Warnings",
        ):
            self.assertIn(label, IMPORT_REVIEW_SOURCE)
        self.assertIn("selectedMatch?.action_eligibility ?? suggestion?.action_eligibility ?? response?.action_eligibility", IMPORT_REVIEW_SOURCE)
        self.assertIn("contract?.fingerprint_conflicts", IMPORT_REVIEW_SOURCE)
        self.assertIn("contract?.recording_id_conflicts", IMPORT_REVIEW_SOURCE)
        self.assertIn("contract?.title_mismatch_warnings", IMPORT_REVIEW_SOURCE)
        self.assertNotIn("setSelectedMatches((current) => ({ ...current, [item.id]: buildCandidateSelectedMatch", IMPORT_REVIEW_SOURCE)

    def test_find_match_consumes_deterministic_selected_match_and_ai_warning(self):
        fn = _section(IMPORT_REVIEW_SOURCE, "const runSuggest = useCallback(", "const startApply = useCallback(")
        self.assertIn("const backendSelectedMatch = response.selected_match as unknown as SelectedMatch | undefined", fn)
        self.assertIn("setSelectedMatches((current) => ({ ...current, [item.id]: backendSelectedMatch }))", fn)
        self.assertIn("aiAvailable === false ? 'warning' : 'success'", fn)
        self.assertIn("Matched using MusicBrainz and AcoustID", fn)
        self.assertIn("optionalAiWarning(errorMessage(err))", fn)
        # Raw error text never reaches the page (PR #891 review R4).
        self.assertIn("findMatchFailureMessage(err)", fn)
        self.assertIn("AI ranking was skipped because no provider is configured.", IMPORT_REVIEW_SOURCE)

class ImportReviewManualIdBehaviorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp, cls.env_patcher, cls.app_module, cls.orig_app = _load_app_for_manual_id_tests()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.app_module.lib._close()
        except Exception:
            pass
        # The AI batch store holds a WAL anchor connection; release it so
        # Windows can delete the temp dir.
        from backend import ai_batch_state_service as batch_state
        with batch_state._ai_batch_store_registry_lock:
            for store in batch_state._ai_batch_store_registry.values():
                store.close()
            batch_state._ai_batch_store_registry.clear()
        cls.env_patcher.stop()
        cls.tmp.cleanup()
        if cls.orig_app is not None:
            sys.modules["app"] = cls.orig_app
        else:
            sys.modules.pop("app", None)

    def setUp(self):
        self.client = self.app_module.app.test_client()

    def _post(self, value: str, target_kind: str = "album"):
        return self.client.post(
            "/api/import-review/manual-id/validate",
            json={"musicbrainz_id": value, "target_kind": target_kind, "path": "/tmp/manual-album", "item_id": 42},
        )

    def test_release_url_resolves_release_group_and_importable_match_without_ai_keys(self):
        with patch_app_family(self.app_module, "_fetch_mb_release_tracklist", return_value=_tracklist()), \
             patch_app_family(self.app_module, "_candidate_track_comparison_payload", return_value=_comparison()), \
             patch_app_family(self.app_module, "_run_ai_release_preflight", return_value={"ok": True}):
            response = self._post(f"https://musicbrainz.org/release/{RELEASE_ID}?foo=bar#frag")

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["entity_type"], "release")
        self.assertEqual(body["release_group_id"], RGID)
        self.assertEqual(body["representative_release_id"], RELEASE_ID)
        self.assertEqual(body["selected_match"]["source"], "manual")
        self.assertTrue(body["selected_match"]["is_importable"])

    def test_release_group_url_selects_representative_release_before_validation(self):
        candidates = [{"mb_albumid": ALT_RELEASE_ID, "mb_releasegroupid": RGID, "title": "Edition"}]
        with patch_app_family(self.app_module, "_mb_release_group_candidates", return_value=candidates), \
             patch_app_family(self.app_module, "_fetch_mb_release_tracklist", return_value=_tracklist(ALT_RELEASE_ID)), \
             patch_app_family(self.app_module, "_candidate_track_comparison_payload", return_value=_comparison(ALT_RELEASE_ID)), \
             patch_app_family(self.app_module, "_run_ai_release_preflight", return_value={"ok": True}):
            response = self._post(f"https://musicbrainz.org/release-group/{RGID}/")

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["entity_type"], "release-group")
        self.assertEqual(body["release_group_id"], RGID)
        self.assertEqual(body["representative_release_id"], ALT_RELEASE_ID)
        self.assertEqual(body["selected_match"]["representative_release_id"], ALT_RELEASE_ID)
        self.assertEqual(body["release_group_candidates"], candidates)

    def test_recording_url_validates_recording_for_singleton_item(self):
        details = {
            "recording_id": RECORDING_ID,
            "recording_title": "Song",
            "recording_artist": "Manual Artist",
            "linked_releases": [{"mb_albumid": RELEASE_ID, "mb_releasegroupid": RGID}],
        }
        fake_item = type("Item", (), {"title": "Song", "artist": "Manual Artist", "album": "", "albumartist": "", "year": "", "length": 180})()
        with patch_app_family(self.app_module, "_fetch_mb_recording_details", return_value=details), \
             mock.patch.object(self.app_module.lib, "get_item", return_value=fake_item):
            response = self._post(f"https://musicbrainz.org/recording/{RECORDING_ID}", target_kind="item")

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["entity_type"], "recording")
        self.assertEqual(body["mb_trackid"], RECORDING_ID)
        self.assertEqual(body["selected_recording_candidate"]["mb_trackid"], RECORDING_ID)
        self.assertEqual(body["recording_candidates"][0]["source"], "manual")

    def test_wrong_entity_type_is_rejected_behaviorally(self):
        response = self._post(f"https://musicbrainz.org/recording/{RECORDING_ID}", target_kind="album")
        self.assertEqual(response.status_code, 400)
        self.assertIn("requires album Release or Release Group ID", response.get_json()["error"])

    def assertNoSensitiveExceptionDetails(self, response):
        text = response.get_data(as_text=True)
        for forbidden in ("super-secret-key", "/database/internal/path", "Traceback", 'File "', "line 7"):
            self.assertNotIn(forbidden, text)

    def test_unexpected_manual_release_lookup_exception_is_sanitized(self):
        with patch_app_family(self.app_module, "_fetch_mb_release_tracklist", side_effect=RuntimeError(SENSITIVE_EXCEPTION_TEXT)):
            response = self._post(f"https://musicbrainz.org/release/{RELEASE_ID}")

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.get_json()["error"], "MusicBrainz validation could not be completed.")
        self.assertNoSensitiveExceptionDetails(response)

    def test_manual_track_comparison_failure_does_not_leak_nested_error(self):
        with patch_app_family(self.app_module, "_fetch_mb_release_tracklist", return_value=_tracklist()), \
             patch_app_family(self.app_module, "_candidate_track_comparison_payload", return_value={"ok": False, "error": SENSITIVE_EXCEPTION_TEXT}):
            response = self._post(f"https://musicbrainz.org/release/{RELEASE_ID}")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"], "Track comparison could not be completed.")
        self.assertNoSensitiveExceptionDetails(response)

    def test_candidate_track_endpoint_local_scan_exception_is_sanitized(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve() / "manual-album"
            folder.mkdir()
            with patch_app_family(self.app_module, "DOWNLOADS_ROOT", Path(tmp).resolve()), \
                 patch_app_family(self.app_module, "_DOWNLOADS_ROOTS", [Path(tmp).resolve()]), \
                 patch_app_family(self.app_module, "_candidate_track_local_candidates", side_effect=RuntimeError(SENSITIVE_EXCEPTION_TEXT)):
                response = self.client.get(f"/api/candidates/{RELEASE_ID}/tracks", query_string={"folder": str(folder)})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"], "Track comparison could not be completed.")
        self.assertNoSensitiveExceptionDetails(response)

    def test_candidate_track_endpoint_musicbrainz_error_is_sanitized(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve() / "manual-album"
            folder.mkdir()
            with patch_app_family(self.app_module, "DOWNLOADS_ROOT", Path(tmp).resolve()), \
                 patch_app_family(self.app_module, "_DOWNLOADS_ROOTS", [Path(tmp).resolve()]), \
                 patch_app_family(self.app_module, "_candidate_track_local_candidates", return_value=[]), \
                 patch_app_family(self.app_module, "_fetch_mb_release_tracklist", return_value={"ok": False, "error": SENSITIVE_EXCEPTION_TEXT}):
                response = self.client.get(f"/api/candidates/{RELEASE_ID}/tracks", query_string={"folder": str(folder)})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"], "MusicBrainz lookup failed.")
        self.assertNoSensitiveExceptionDetails(response)

    def test_redact_security_text_fully_redacts_bearer_and_basic_auth_values(self):
        redact = self.app_module._redact_security_text
        cases = [
            "Authorization: Bearer abc123xyzSECRETTOKEN",
            "Authorization=Bearer abc123xyzSECRETTOKEN",
            "Authorization: Basic dXNlcjpwYXNzd29yZA==",
        ]
        for text in cases:
            result = redact(text)
            self.assertNotIn("abc123xyzSECRETTOKEN", result)
            self.assertNotIn("dXNlcjpwYXNzd29yZA==", result)
            self.assertIn("[REDACTED]", result)

    def test_redact_security_text_is_idempotent(self):
        redact = self.app_module._redact_security_text
        cases = [
            "token=supersecretvalue",
            "Authorization: Bearer abc123xyzSECRETTOKEN",
            "api_key: my-secret-key-123",
        ]
        for text in cases:
            first = redact(text)
            second = redact(first)
            third = redact(second)
            self.assertEqual(first, second)
            self.assertEqual(second, third)
            self.assertNotIn("]]", third)

    def test_manual_match_builder_keeps_target_preview_eligible_contract(self):
        selected = self.app_module._import_review_build_revalidated_match(
            {"suggestion": {"confidence": "high", "identity_validated": True}},
            _comparison(),
            {"ok": True, "matches": 1, "expected": 1, "audio_count": 1, "match_ratio": 1.0, "source_match_ratio": 1.0},
        )
        self.assertEqual(selected["release_group_id"], RGID)
        self.assertEqual(selected["representative_release_id"], RELEASE_ID)
        self.assertTrue(selected["is_importable"])
        self.assertTrue(selected["auto_fix_eligible"])
        # An auto-importable safe match is of course also human-confirmable.
        self.assertTrue(selected["manual_import_allowed"])

    def test_rg_resolved_no_conflict_is_human_confirmable_even_when_auto_blocked(self):
        # #813: the reported dead end. A correct album (Release Group resolved,
        # every local track matched, no conflict) whose recordings are simply
        # not in AcoustID gets action_allowed=False from the canonical decision,
        # so it is NOT auto-importable -- but a human may still deliberately
        # confirm-and-import it. is_importable stays False (auto gate untouched);
        # manual_import_allowed is True so the UI can offer "Confirm & import".
        preflight = {
            "ok": True, "matches": 1, "expected": 1, "audio_count": 1,
            "match_ratio": 1.0, "source_match_ratio": 1.0,
            "matching_decision": {
                "action_allowed": False, "manual_import_allowed": True,
                "conflicts": [], "warnings": ["acoustid_no_result"],
                "explanation": ("AcoustID returned no fingerprint match for these files "
                                "(the recording is not in the AcoustID database): "
                                "confirm the match manually in Review."),
            },
        }
        selected = self.app_module._import_review_build_revalidated_match(
            {"suggestion": {"identity_validated": True}}, _comparison(), preflight)
        self.assertFalse(selected["is_importable"])          # auto gate still closed
        self.assertFalse(selected["auto_fix_eligible"])       # never auto-enqueued
        self.assertTrue(selected["manual_import_allowed"])    # human may confirm
        self.assertNotIn("ACOUSTID_API_KEY", selected["preflight_reason"])

    def test_hard_conflict_is_never_human_confirmable(self):
        # A canonical hard conflict (wrong RG, artist/recording contradiction)
        # is real evidence against the match: not auto-importable AND not
        # human-confirmable.
        preflight = {
            "ok": True, "matches": 1, "expected": 1, "audio_count": 1,
            "match_ratio": 1.0, "source_match_ratio": 1.0,
            "matching_decision": {
                "action_allowed": False, "manual_import_allowed": False,
                "conflicts": ["artist_id_conflict"], "warnings": [],
            },
        }
        selected = self.app_module._import_review_build_revalidated_match(
            {"suggestion": {"identity_validated": True}}, _comparison(), preflight)
        self.assertFalse(selected["is_importable"])
        self.assertFalse(selected["manual_import_allowed"])

    def test_acoustid_release_mismatch_is_never_human_confirmable(self):
        # The fingerprint points at a DIFFERENT release: withhold both the auto
        # and the manual-confirm affordance.
        preflight = {
            "ok": True, "matches": 1, "expected": 1, "audio_count": 1,
            "match_ratio": 1.0, "source_match_ratio": 1.0,
            "acoustid_mismatch": True,
            "matching_decision": {"action_allowed": False, "manual_import_allowed": True,
                                  "conflicts": [], "warnings": []},
        }
        selected = self.app_module._import_review_build_revalidated_match(
            {"suggestion": {"identity_validated": True}}, _comparison(), preflight)
        self.assertFalse(selected["manual_import_allowed"])

    def test_revalidated_score_ignores_ai_label_and_stored_scores(self):
        # QA B1 (#521): 3/10 track evidence must not become auto-fixable
        # because the AI said "high" or a stale stored score says 0.95.
        comparison = _comparison()
        comparison.update({
            "mb_track_count": 10, "local_track_count": 10, "matched_count": 3,
            "comparison": [{"status": "matched", "local_title": "Song", "mb_title": "Song"}] * 3,
            "preflight": {"ok": True, "matches": 3, "expected": 10, "audio_count": 10,
                          "match_ratio": 0.3, "source_match_ratio": 0.3},
        })
        preflight = dict(comparison["preflight"])
        for suggestion in (
            {"confidence": "high"},
            {"confidence": "high", "confidence_score": 0.95, "match_total": 0.97, "score": 99},
        ):
            with self.subTest(suggestion=suggestion):
                selected = self.app_module._import_review_build_revalidated_match(
                    {"suggestion": suggestion}, comparison, preflight)
                self.assertTrue(selected["is_importable"])
                self.assertLessEqual(selected["confidence_score"], 0.3)
                self.assertFalse(selected["auto_fix_eligible"])
                self.assertEqual(selected["confidence_level"], "low")
        # Strong deterministic evidence alone is still eligible, AI label "low" notwithstanding.
        strong = self.app_module._import_review_build_revalidated_match(
            {"suggestion": {"confidence": "low", "identity_validated": True}}, _comparison(),
            {"ok": True, "matches": 1, "expected": 1, "audio_count": 1, "match_ratio": 1.0, "source_match_ratio": 1.0})
        self.assertTrue(strong["auto_fix_eligible"])
        self.assertEqual(strong["confidence_score"], 1.0)

    def test_revalidation_keeps_the_ai_artist_gate(self):
        # #521 P1: Release Group membership alone must not clear an artist
        # rejection, or bulk revalidate + auto_enqueue imports a wrong artist.
        preflight = {"ok": True, "matches": 1, "expected": 1, "audio_count": 1,
                     "match_ratio": 1.0, "source_match_ratio": 1.0}
        build = self.app_module._import_review_build_revalidated_match
        wrong = dict(_comparison(), release_artist="Vitalic")
        folder_item = {"suggestion": {}, "evidence": {"folder": {"guessed_artist": "Voyager"}}}

        rechecked = build(folder_item, wrong, preflight)
        self.assertIs(rechecked["identity_validated"], False)
        self.assertFalse(rechecked["is_importable"])
        self.assertFalse(rechecked["auto_fix_eligible"])
        self.assertEqual(rechecked["preflight_status"], "failed")
        self.assertIn("artist mismatch", rechecked["candidate_identity_error"])

        # No folder artist to re-check against: the stored rejection stands.
        stored_error = ("Rejected: artist mismatch. Album title matched, but candidate artist is "
                        "Vitalic and source artist is Voyager.")
        stored = build({"suggestion": {"identity_validated": False,
                                       "candidate_identity_error": stored_error}},
                       _comparison(), preflight)
        self.assertIs(stored["identity_validated"], False)
        self.assertEqual(stored["candidate_identity_error"], stored_error)
        self.assertFalse(stored["is_importable"])

        # A stored Release Group membership error is recomputed, not sticky.
        membership = build({"suggestion": {"identity_validated": False,
                                           "candidate_identity_error": "Representative Release ID rejected."}},
                           _comparison(), preflight)
        self.assertTrue(membership["is_importable"])

        # Matching artist, and the manual-ID path (no evidence), stay importable.
        right = dict(_comparison(), release_artist="Voyager")
        self.assertTrue(build(folder_item, right, preflight)["is_importable"])
        self.assertTrue(build({"suggestion": {}}, wrong, preflight)["is_importable"])

    def test_artist_rejection_survives_a_membership_failed_revalidation(self):
        # #521 N1: a revalidation that fails Release Group membership must not
        # replace the stored artist rejection, or the next passing revalidation
        # (artist unknown) finds no artist verdict and turns importable.
        preflight = {"ok": True, "matches": 1, "expected": 1, "audio_count": 1,
                     "match_ratio": 1.0, "source_match_ratio": 1.0}
        build = self.app_module._import_review_build_revalidated_match
        stored_error = ("Rejected: artist mismatch. Album title matched, but candidate artist is "
                        "Vitalic and source artist is Voyager.")
        membership_error = "Representative Release ID rejected: it does not belong to selected Release Group."
        failed_membership = dict(_comparison(), identity_validated=False,
                                 candidate_identity_error=membership_error)

        first = build({"suggestion": {"identity_validated": False,
                                      "candidate_identity_error": stored_error}},
                      failed_membership, preflight)
        self.assertIs(first["identity_validated"], False)
        self.assertTrue(first["candidate_identity_error"].startswith(stored_error))
        self.assertIn(membership_error, first["candidate_identity_error"])

        # The stored suggestion now carries the first result; membership passes.
        second = build({"suggestion": {"identity_validated": False,
                                       "candidate_identity_error": first["candidate_identity_error"]}},
                       _comparison(), preflight)
        self.assertIs(second["identity_validated"], False)
        self.assertFalse(second["is_importable"])
        self.assertTrue(second["candidate_identity_error"].startswith("Rejected: artist mismatch."))

        # With both artists known the gate re-runs and leads the error too.
        folder_item = {"suggestion": {}, "evidence": {"folder": {"guessed_artist": "Voyager"}}}
        rerun = build(folder_item, dict(failed_membership, release_artist="Vitalic"), preflight)
        self.assertTrue(rerun["candidate_identity_error"].startswith("Rejected: artist mismatch."))
        self.assertIn(membership_error, rerun["candidate_identity_error"])


class AiBatchStoreConnectionTests(unittest.TestCase):
    def test_each_call_closes_its_connection(self):
        # A leaked handle kept ai_batch_state.db locked on Windows, failing
        # this module's tearDownClass with WinError 32.
        import sqlite3
        from backend.ai_batch_state_store import AiBatchStateStore
        with tempfile.TemporaryDirectory() as tmp:
            store = AiBatchStateStore(Path(tmp) / "ai_batch_state.db")
            with store._get_conn() as conn:
                conn.execute("SELECT 1")
            with self.assertRaises(sqlite3.ProgrammingError):
                conn.execute("SELECT 1")
            store.close()  # the WAL anchor is the one handle kept open


if __name__ == "__main__":
    unittest.main()
