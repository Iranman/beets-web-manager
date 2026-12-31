"""QA #1042: adversarial checks on the resumable Lidarr wanted-list walk."""
import json
import random
import time
import urllib.error
from unittest import mock

from tests.test_lidarr_wanted_incremental import FakeLidarr, _FakeCase

import backend.acquisition_service as acq


class StepBackTests(_FakeCase):
    def test_random_removals_never_lose_a_row_that_stayed_wanted(self):
        for seed in range(25):
            with self.subTest(seed=seed):
                self.walk_file.unlink(missing_ok=True)
                rng = random.Random(seed)
                fake = FakeLidarr(6500, seconds_per_request=0.0)
                original = {r["id"] for r in fake.records}
                removed = set()

                def churn(page):
                    if rng.random() < 0.5 and len(fake.records) > 100:
                        for _ in range(rng.randint(1, 1800)):
                            if len(fake.records) <= 100:
                                break
                            removed.add(fake.records.pop(rng.randrange(len(fake.records)))["id"])
                fake.before_page = churn
                rows, error = self._run(fake)
                got = {r["lidarr_id"] for r in rows}
                if error == "":
                    self.assertTrue(original - removed <= got, "a still-wanted row was missed")
                self.assertEqual(len(got), len(rows))  # no duplicates

    def test_additions_at_the_front_mid_walk_reread_the_pass_and_finish(self):
        fake = FakeLidarr(5000, seconds_per_request=0.0)
        added = []

        def new_release(page):
            if page == 3 and not added:
                added.append(1)
                fake.records.insert(0, dict(fake.records[0], id=90_001, foreignAlbumId=acq._s("0009ffff-0000-4000-8000-000000000000")))
        fake.before_page = new_release
        rows, error = self._run(fake)
        self.assertEqual(error, "")
        self.assertEqual({r["lidarr_id"] for r in rows}, {r["id"] for r in fake.records})
        self.assertEqual(len(rows), 5001)


class CheckpointAgeTests(_FakeCase):
    def test_failed_resumes_refresh_updated_at_so_an_old_walk_never_expires(self):
        """A walk started days ago, kept alive by failing resumes, must start over."""
        fake = FakeLidarr(3000, seconds_per_request=25.0)
        rows, error = self._run(fake, budget=60)  # reads part of the list
        self.assertEqual(error, acq.LIDARR_WANTED_OVER_BUDGET)
        saved = json.loads(self.walk_file.read_text(encoding="utf-8"))
        saved["started_at"] = time.time() - 3 * 86400  # three days of failing resumes...
        saved["updated_at"] = time.time() - 60         # ...each one re-saving the walk
        self.walk_file.write_text(json.dumps(saved), encoding="utf-8")
        removed = fake.records.pop(0)["id"]             # imported by Lidarr since day 1
        fake.pages.clear()
        rows, error = self._run(fake)
        self.assertEqual(error, "")
        self.assertNotIn(removed, {r["lidarr_id"] for r in rows},
                         "a row Lidarr stopped wanting days ago is published as a fresh, complete list")

    def test_keeps_moving_is_not_a_permanent_wedge(self):
        fake = FakeLidarr(3000, seconds_per_request=0.0)
        walk = acq.lidarr_wanted_walk_new()
        walk.update(reads=10_000, page=2, max_read=1, prev_total=3000, total=3000)
        self.walk_file.write_text(json.dumps(walk), encoding="utf-8")
        for _ in range(3):
            rows, error = self._run(fake)
        self.assertEqual(error, "", "the walk keeps failing on its persisted read counter")


class CorruptCheckpointTests(_FakeCase):
    def test_wrong_element_types_do_not_raise_out_of_the_fetch(self):
        for key, value in (("seen_ids", [[1, 2]]), ("pass_ids", [True]),  # valid JSON, wrong element type
                           ("rows", [{"lidarr_id": [1]}])):
            with self.subTest(key=key):
                walk = acq.lidarr_wanted_walk_new()
                walk[key] = value
                self.walk_file.write_text(json.dumps(walk), encoding="utf-8")
                fake = FakeLidarr(1500, seconds_per_request=0.0)
                rows, error = self._run(fake)
                self.assertEqual((len(rows), error), (1500, ""))


    def test_an_out_of_range_cursor_starts_over(self):
        for over in ({"page": 0}, {"page": -3}, {"pass": -1}, {"pass": 2}):
            with self.subTest(**over):
                walk = dict(acq.lidarr_wanted_walk_new(), **over)
                self.walk_file.write_text(json.dumps(walk), encoding="utf-8")
                loaded = acq._lidarr_walk_load(False)
                self.assertEqual((loaded["page"], loaded["pass"]), (1, 0))
                rows, error = self._run(FakeLidarr(1500, seconds_per_request=0.0))
                self.assertEqual((len(rows), error), (1500, ""))


class CheckpointPrivacyAndWindowTests(_FakeCase):
    def test_checkpoint_never_holds_the_lidarr_url(self):
        secret_url = "http://user:hunter2@lidarr.example:8686"
        with mock.patch.object(acq, "LIDARR_URL", secret_url):
            self._run(FakeLidarr(3000, seconds_per_request=25.0), budget=60)
            text = self.walk_file.read_text(encoding="utf-8")
            self.assertNotIn("hunter2", text)
            self.assertNotIn("lidarr.example", text)
            self.assertEqual(acq._lidarr_walk_load(False)["page"], json.loads(text)["page"])  # same Lidarr resumes

    def test_walk_older_than_the_snapshot_window_starts_over(self):
        self.assertEqual(acq._LIDARR_WALK_MAX_AGE, acq.ACQ_QUEUE_MAX_AGE)
        walk = dict(acq.lidarr_wanted_walk_new(), page=2, started_at=time.time() - acq.ACQ_QUEUE_MAX_AGE - 60)
        self.walk_file.write_text(json.dumps(walk), encoding="utf-8")
        fake = FakeLidarr(1500, seconds_per_request=0.0)
        rows, error = self._run(fake)
        self.assertEqual((len(rows), error, fake.pages), (1500, "", [1, 2]))

