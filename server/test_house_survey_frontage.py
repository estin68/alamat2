import os
import tempfile
import unittest
from copy import deepcopy
from math import atan2, degrees, hypot
from pathlib import Path
from unittest.mock import patch

from shapely.geometry import shape

from house_survey import SurveyService
from house_survey_fixture import ROAD, coords, point, rectangle
from house_survey_frontage import replace_reviewed_rows, revised_targets, rows_to_review
from house_survey_geometry import SurveyGeometry
from house_survey_google import GoogleSurvey, survey_model
from house_survey_store import SurveyStore
from street_view_geometry import SIZE, ray_pixel


class FrontageReviewTest(unittest.TestCase):
    def setUp(self):
        self.geo = SurveyGeometry(shape(rectangle(-1, 5, 25, 25)))
        self.start = coords(0, 6)
        wide = {"id": "a"*32, "geometry": rectangle(0, 6, 12, 24), "road": ROAD,
                "frontage": [point(0, 6), point(12, 6)], "anchor": coords(6, 16)}
        ambiguous = {"id": "b"*32, "geometry": rectangle(12, 6, 24, 24),
                     "road": ROAD, "issue": "uncertain_outline"}
        self.plan = self.geo.plan([wide, ambiguous], self.start)
        self.row, = rows_to_review(self.geo, self.plan)
        self.views, homes = [], []
        for i, (camera_x, lo, hi) in enumerate([(5, 3, 6), (8, 6, 10), (20, 18, 22)], 1):
            pose = {"point": coords(camera_x, 0), "pano": str(i), "heading": 0, "fov": 90, "pitch": -3}
            self.views.append({"pose": pose, "raw": str(i).encode()})

            def pixel(x):
                dx = x-camera_x
                p = ray_pixel(pose, degrees(atan2(dx, 7)), degrees(atan2(-2.55, hypot(dx, 7))))
                return [round(v / SIZE * 1000) for v in p]

            homes.append({"gateCue": str(i), "dividerCue": "shared wall", "rightFront": (250, 500, 1000)[i-1],
                          "rightRear": (250, 500, 1000)[i-1], "views": [
                              {"view": i, "leftPost": pixel(lo), "rightPost": pixel(hi)}]})
        self.result = {"complete": True, "homes": homes}

    def test_gates_refine_both_wide_home_and_uncertain_part_of_row(self):
        targets = revised_targets(self.row, self.result, self.views)
        self.assertEqual(len(targets), 3)
        ordered, gaps, obstacles = replace_reviewed_rows(self.geo, self.start, self.plan, [(self.row, targets)])
        self.assertEqual([h["gateBoundary"]["cue"] for h in ordered], ["1", "2", "3"])
        self.assertEqual((gaps, obstacles), ([], []))
        for a, b in zip(ordered, ordered[1:]):
            self.assertLess(self.geo.polygon(a).intersection(self.geo.polygon(b)).area, .01)

    def test_same_gate_twice_or_incomplete_row_preserves_original_map(self):
        duplicate = deepcopy(self.result)
        duplicate["homes"][1]["views"] = duplicate["homes"][0]["views"]
        for result in (duplicate, {**self.result, "complete": False}):
            targets = revised_targets(self.row, result, self.views)
            self.assertEqual(targets, [])
            self.assertEqual(replace_reviewed_rows(self.geo, self.start, self.plan, [(self.row, targets)]), self.plan)

    def test_review_survives_worker_restart_without_repeating_vision(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"survey.sqlite3"
            store = SurveyStore(path, Path(tmp)/"evidence")
            run = store.create("test-frontage-gates", "google", self.geo.area.__geo_interface__, self.start)
            row, owner = store.claim()
            store.save_tile(run, owner, 0, [*self.plan[0], *self.plan[1]])
            targets = revised_targets(self.row, self.result, self.views)
            provider = type("Provider", (), {"partition": lambda p, a: [0]})()
            with patch.object(provider, "review_frontage", return_value=(targets, self.views), create=True) as check:
                SurveyService(store).partition(row, owner, self.geo, provider)
                reopened = SurveyStore(path, store.evidence)
                SurveyService(reopened).partition(row, owner, self.geo, provider)
            check.assert_called_once()
            self.assertEqual(len(reopened.snapshot(run)["houses"]), 3)
            for home in reopened.snapshot(run)["houses"]:
                v = home["gateBoundary"]["views"][0]
                self.assertEqual((store.evidence/run/"frontage"/v["sha256"]).read_bytes(), v["pose"]["pano"].encode())

    def test_live_configuration_and_camera_share_the_default_sol_model(self):
        with patch.dict(os.environ, {"ALAMAT_HOUSE_SURVEY_MODEL": "", "GOOGLE_MAPS_STATIC_API_KEY": "test",
                                    "GOOGLE_STREET_VIEW_API_KEY": "test", "OPENAI_API_KEY": "test"}):
            with patch.object(GoogleSurvey, "check_access"):
                self.assertEqual(GoogleSurvey(lambda _: None).vision_model, "gpt-6.2-sol")
            self.assertEqual(SurveyService.configuration()["model"], survey_model())
        with patch.dict(os.environ, {"ALAMAT_HOUSE_SURVEY_MODEL": "custom-model"}):
            self.assertEqual(survey_model(), "custom-model")
