import unittest
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from house_survey_fixture import coords, rectangle
from house_survey_google import SurveyError
from house_survey_store import Interrupted, SurveyStore, parsed


class CensusStoreTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = SurveyStore(self.root / "survey.db", self.root / "evidence")
        self.selection = rectangle(0, 0, 30, 25)
        self.start = coords(2, 2)
        self.nonce = "review-preview-one"
        self.run = self.create(self.nonce, preview=True)
        _, self.owner = self.store.claim()
        self.pose = {"pano": "example", "point": coords(5, 0), "heading": 12, "pitch": 0, "fov": 80}

    def create(self, nonce, **kwargs):
        return self.store.create(nonce, "google", self.selection, self.start, **kwargs)

    def add_segment(self):
        with self.store.write(self.run, self.owner, running=True) as db:
            db.execute("INSERT INTO survey_census_segments(run,id,core) VALUES (?,?,?)",
                       (self.run, "row", "{}"))

    def test_finished_preview_survives_late_cancel_and_can_be_promoted_once(self):
        self.store.plan(self.run, self.owner, ([], [], []))
        self.assertFalse(self.store.cancel_preview(self.nonce))
        self.store.release(self.run, self.owner)
        self.assertEqual(self.store.snapshot(self.run)["state"], "outlined")
        self.assertEqual(self.create(self.nonce), self.run)
        self.assertEqual(self.create(self.nonce), self.run)
        self.assertFalse(self.store.cancel_preview(self.nonce))
        self.assertFalse(self.store.snapshot(self.run)["previewOnly"])

    def test_migration_restores_only_previously_finished_cancelled_previews(self):
        self.store.plan(self.run, self.owner, ([], [], []))
        self.store.release(self.run, self.owner)
        pending = self.create("previously-cancelled", preview=True)
        self.store.cancel_preview("previously-cancelled")
        self.store.cancel_preview("request-on-its-way")
        with self.store.write() as db:
            db.execute("UPDATE survey_previews SET cancelled=1 WHERE nonce=?", (self.nonce,))
            db.execute("UPDATE survey_runs SET state='cancelled' WHERE id=?", (self.run,))
            db.execute("PRAGMA user_version=5")
        self.store = SurveyStore(self.store.path, self.store.evidence)
        self.assertEqual(self.store.snapshot(self.run)["state"], "outlined")
        self.assertEqual(self.create(self.nonce), self.run)
        self.assertEqual(self.store.snapshot(pending)["state"], "cancelled")
        for nonce in ("previously-cancelled", "request-on-its-way"):
            with self.assertRaises(SurveyError) as err:
                self.create(nonce, preview=True)
            self.assertEqual(err.exception.code, "preview_cancelled")

    def test_pause_fences_an_inflight_tile_and_manual_retry_restores_retry_budget(self):
        self.store.control(self.run, "pause")
        with self.assertRaises(Interrupted):
            self.store.save_tile(self.run, self.owner, 0, [{"censusInventory": 1}])
        self.assertFalse(self.store.tiles(self.run))
        self.store.release(self.run, self.owner)
        with self.store.write() as db:
            db.execute("UPDATE survey_runs SET retries=4, retry_after=9999999999 WHERE id=?", (self.run,))
        self.create(self.nonce, preview=True, retry_preview=True)
        _, owner = self.store.claim()
        self.assertIsNotNone(owner)
        self.store.release(self.run, owner, problem={"code": "vision_unavailable", "message": "retry"})
        with closing(self.store.connect()) as db:
            row = self.store.run_row(db, self.run)
            self.assertEqual((row["state"], row["retries"]), ("queued", 1))
        self.create(self.nonce, preview=True, retry_preview=True)
        self.assertEqual(self.store.claim(), (None, None))

    def test_corrupt_cached_frame_is_repaired_even_for_identical_provider_bytes(self):
        photo = ("jpg", b"same original pixels")
        capture = Mock(return_value=photo)
        self.assertEqual(self.store.census_frame(self.run, self.owner, self.pose, capture), photo)
        digest = sha256(photo[1]).hexdigest()
        (self.store.evidence / self.run / "frontage" / digest).write_bytes(b"corrupt")
        self.assertIsNone(self.store.frontage_photo(self.run, digest))
        self.assertEqual(self.store.census_frame(self.run, self.owner, self.pose, capture), photo)
        self.assertEqual(self.store.frontage_photo(self.run, digest), photo[1])
        reopened = SurveyStore(self.store.path, self.store.evidence)
        self.assertEqual(reopened.census_frame(self.run, self.owner, self.pose, capture), photo)
        self.assertEqual(capture.call_count, 2)

    def test_billed_response_arriving_after_cancellation_counts_without_reopening_work(self):
        self.store.dispatch(self.run, self.owner, "frontage_agent")
        self.store.cancel_preview(self.nonce)
        usage = {"requests": 1, "inputTokens": 109, "cachedInputTokens": 77, "outputTokens": 11}
        self.store.record_census_usage(self.run, "frontage_agent", "sol", usage)
        snapshot = self.store.snapshot(self.run)
        self.assertEqual(snapshot["boundaryUsage"], [{"kind": "frontage_agent", "model": "sol", **usage}])
        self.assertEqual(snapshot["state"], "cancelled")
        with self.assertRaises(Interrupted):
            self.store.save_tile(self.run, self.owner, 0, [])

    def test_all_indexed_views_survive_reopen_and_checkpoint_replay(self):
        self.add_segment()
        views = [{"pose": self.pose, "raw": b"seen gate"}, {"pose": {**self.pose, "heading": 27}, "raw": b"empty street"}]
        first = sha256(views[0]["raw"]).hexdigest()
        reading = {"homes": [], "reason": "partial"}
        self.store.save_census_initial(self.run, self.owner, "row", reading, views)
        original = self.store.evidence / self.run / "frontage" / first
        original.write_bytes(b"damaged between checkpoints")
        self.assertIsNone(self.store.census_initial_views(self.run, self.owner, "row"))
        home = {"gateBoundary": {"views": [{"sha256": first}]}}
        result = {"houses": [home], "inventory": reading}
        self.store.census_result(self.run, self.owner, "row", result, views)
        self.store.census_result(self.run, self.owner, "row", {"houses": [], "inventory": {}}, [])
        reopened = SurveyStore(self.store.path, self.store.evidence)
        self.assertIsNone(reopened.census_initial(self.run, self.owner, "row"))
        with closing(reopened.connect()) as db:
            saved = parsed(db.execute("SELECT result FROM survey_census_segments WHERE run=?", (self.run,)).fetchone()[0])
        self.assertEqual(saved["houses"][0]["gateBoundary"]["run"], self.run)
        self.assertEqual(saved["inventory"], reading)
        for entry, view in zip(saved["viewIndex"], views, strict=True):
            self.assertEqual(entry["pose"], view["pose"])
            self.assertEqual(reopened.frontage_photo(self.run, entry["sha256"]), view["raw"])

    def test_missing_proof_cannot_publish_a_result(self):
        self.add_segment()
        missing = sha256(b"missing source").hexdigest()
        with self.assertRaises(SurveyError) as err:
            self.store.census_result(self.run, self.owner, "row",
                                     {"houses": [{"gateBoundary": {"views": [{"sha256": missing}]}}]}, [])
        self.assertEqual(err.exception.code, "missing_evidence")
        with closing(self.store.connect()) as db:
            self.assertIsNone(db.execute("SELECT result FROM survey_census_segments WHERE run=?", (self.run,)).fetchone()[0])
