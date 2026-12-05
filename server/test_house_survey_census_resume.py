import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from PIL import Image

from house_survey import SurveyService
from house_survey_fixture import coords
from house_survey_google import SurveyError
from house_survey_store import SurveyStore
from test_house_survey_census import scenario


class CensusResumeTest(TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.database, self.evidence = root / "db", root / "evidence"
        self.store = SurveyStore(self.database, self.evidence)
        geo, self.inventory, _, views, self.outcome = scenario()
        self.views = [{**view, "stationLabel": f"station-{index}"} for index, view in enumerate(views)]
        self.selection = geo.area.__geo_interface__
        self.start = coords(0, 11)
        self.provider = Mock()
        self.provider.partition.return_value = [0]
        self.provider.outlines.return_value = self.inventory
        self.provider.frontage_views.side_effect = lambda _: list(self.views)
        self.provider.frontage_overhead.side_effect = lambda _: Image.new("RGB", (1000, 380))
        first, self.missing, last = self.outcome["homes"]
        self.initial = {**self.outcome, "homes": [first, last]}
        self.provider.census_segment.return_value = self.initial
        self.provider.recheck_frontage.side_effect = self.recheck
        self.dispatch = None
        self.review_failure = None
        self.run = self.store.create("census-resume-001", "google", self.selection, self.start, preview=True)
        self.enterContext(patch("house_survey.demo_enabled", return_value=False))

    def service(self):
        return SurveyService(SurveyStore(self.database, self.evidence), self.make_provider)

    def make_provider(self, _):
        def provide(dispatch):
            self.dispatch = dispatch
            return self.provider
        return provide

    def recheck(self, _segment, views, _overhead, ranges):
        self.assertEqual(views, self.views)
        self.assertEqual(len(ranges), 1)
        if self.review_failure:
            self.review_failure()
        return {"complete": True, "homes": [self.missing], "reason": "checked"}

    def run_steps(self, count):
        for _ in range(count):
            self.assertTrue(self.service().step())

    def assert_resumes_with_primary_saved(self, problem=None):
        state = self.store.snapshot(self.run)
        self.assertEqual(state["state"], "paused")
        if problem:
            self.assertEqual(state["problem"]["code"], problem)
        self.review_failure = None
        self.service().control(self.run, {"action": "resume"})
        self.run_steps(2)
        result = self.store.snapshot(self.run)
        self.assertEqual(result["state"], "outlined")
        self.assertEqual(len(result["houses"]), 3)
        self.provider.census_segment.assert_called_once()
        self.provider.frontage_views.assert_called_once()
        self.assertEqual(self.provider.recheck_frontage.call_count, 2)
        self.assertEqual(self.provider.frontage_overhead.call_count, 2)

    def test_paused_worker_reuses_the_initial_reading_and_original_views(self):
        def interrupt():
            self.store.control(self.run, "pause")
            self.dispatch("frontage_recheck")

        self.review_failure = interrupt
        self.run_steps(2)
        self.assert_resumes_with_primary_saved()

    def test_quota_pause_reuses_the_initial_reading_and_original_views(self):
        def quota():
            raise SurveyError("google_quota", "rate limited", 503)

        self.review_failure = quota
        with patch("house_survey_store.RETRY_DELAYS", ()):
            self.run_steps(2)
        self.assert_resumes_with_primary_saved("google_quota")

    def test_authorization_failure_remains_visible_and_preserves_the_checkpoint(self):
        def denied():
            raise SurveyError("authorization_pending", "authorization pending", 409)

        self.review_failure = denied
        self.run_steps(2)
        self.assert_resumes_with_primary_saved("authorization_pending")

    def test_corrupt_checkpoint_image_rebuilds_the_original_reading(self):
        def pause():
            raise SurveyError("google_paused", "paused", 409)

        self.review_failure = pause
        self.run_steps(2)
        archived = self.evidence / self.run / "frontage"
        next(archived.iterdir()).write_bytes(b"corrupted image")
        self.review_failure = None
        self.service().control(self.run, {"action": "resume"})
        self.run_steps(2)
        result = self.store.snapshot(self.run)
        self.assertEqual(result["state"], "outlined")
        self.assertEqual(len(result["houses"]), 3)
        self.assertEqual(self.provider.census_segment.call_count, 2)
        self.assertEqual(self.provider.frontage_views.call_count, 2)
        self.assertEqual({image.read_bytes() for image in archived.iterdir()}, {view["raw"] for view in self.views})

    def test_vision_error_keeps_witnessed_gates_as_a_partial_result(self):
        def unavailable():
            raise SurveyError("vision_unavailable", "temporary error", 503)

        self.review_failure = unavailable
        self.run_steps(3)
        result = self.store.snapshot(self.run)
        self.assertEqual(result["state"], "outlined")
        self.assertEqual(len(result["houses"]), 2)
        self.assertTrue(result["gaps"])
        self.provider.census_segment.assert_called_once()
        self.provider.recheck_frontage.assert_called_once()

    def test_empty_legacy_tile_inventory_is_still_checkpointed(self):
        self.provider.outlines.return_value = []
        self.provider.street_rows.return_value = []
        self.run_steps(3)
        self.assertEqual(self.store.snapshot(self.run)["state"], "outlined")
        self.provider.street_rows.assert_called_once()

    def test_closed_demo_draft_starts_census_when_live_configuration_is_ready(self):
        service = SurveyService(self.store)
        body = {"requestId": "closed-demo-draft", "selection": self.selection, "start": self.start, "census": True}
        with (patch("house_survey.demo_enabled", return_value=True),
              patch("house_survey.google_configuration", return_value="ready"),
              patch("house_survey.GoogleSurvey.check_access") as require_access,
              patch("house_survey.saved_outlines", return_value={"houses": [], "gaps": []})):
            draft = service.outline_preview(body, "test")
            self.assertEqual(draft["analysis"]["state"], "queued")
            self.assertIsNone(draft["demo"])
            promoted = service.create(body)
        self.assertEqual(require_access.call_count, 3)
        self.assertEqual(promoted["id"], draft["analysis"]["id"])
        self.assertFalse(promoted["previewOnly"])
