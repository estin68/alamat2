import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from shapely.geometry import LineString, MultiLineString, Point, box, mapping, shape

from google_frontage_review import assigned_target, direct_approach, match_outlines
from satellite_vision import METER, Crop, apply_reviews, proposed_outlines, retryable_bends, review_path, street_review_path


def coordinate(point):
    return {"lng": 101.9 + point.x * METER, "lat": 2.7 + point.y * METER}


def walls(*columns):
    return [{"front": [column, 840], "back": [column, 200], "bend": None, "evidence": "Continuous roof seam"}
            for column in columns]


class SatelliteVisionTest(unittest.TestCase):
    def test_projects_each_shared_wall_once(self):
        crop = Crop((0, 0), (1, 0), box(2, 4, 18, 20), (0, 0, 20, 25))
        reading = {"count": 2, "runs": [{"walls": walls(100, 500, 900)}]}
        left, right = (shape(p) for p in proposed_outlines(crop, reading, coordinate))
        self.assertAlmostEqual(left.area / METER ** 2, 128, places=5)
        self.assertEqual(left.intersection(right).area, 0)
        self.assertAlmostEqual(left.boundary.intersection(right.boundary).length / METER, 16)

    def test_rejects_an_outside_house_and_disagreeing_house_count(self):
        crop = Crop((0, 0), (1, 0), box(2, 4, 18, 20), (0, 0, 20, 25))
        self.assertFalse(proposed_outlines(crop, {"count": 1, "runs": [{"walls": walls(0, 400)}]}, coordinate))
        self.assertFalse(proposed_outlines(crop, {"count": 3, "runs": [{"walls": walls(100, 500, 900)}]}, coordinate))

    def test_reversed_bend_is_eligible_for_reread_and_stays_pending(self):
        crop = Crop((0, 0), (1, 0), box(2, 4, 18, 20), (0, 0, 20, 25))
        lines = walls(100, 500)
        lines[0]["bend"] = [90, 150]
        reading = {"count": 1, "runs": [{"walls": lines}]}
        self.assertTrue(retryable_bends(crop, reading, coordinate))
        self.assertFalse(proposed_outlines(crop, reading, coordinate))
        self.assertEqual(lines[0]["bend"], [90, 150])

    def test_review_adds_only_the_clear_house_and_expires_when_imagery_changes(self):
        bounds = (101.9, 2.7, 101.9 + 20 * METER, 2.7 + 16 * METER)
        target = {"type": "Feature", "geometry": mapping(box(*bounds)),
                  "properties": {"kind": "unresolved", "id": "street/pending-1", "rowId": "row"}}
        house = mapping(box(bounds[0], bounds[1], bounds[0] + 8 * METER, bounds[3]))
        with tempfile.TemporaryDirectory() as tmp, patch("satellite_vision.REVIEWS", Path(tmp)):
            versions = ("imagery",)
            path = review_path(versions, target)
            path.parent.mkdir()
            path.write_text(json.dumps({"reading": {"count": 1}, "outlines": [house]}))
            (cell, pending), summary = apply_reviews([target], versions)
            self.assertEqual(summary, {"visionReviewed": 1, "visionRefined": 1})
            self.assertTrue(cell["properties"]["visionRefined"])
            self.assertEqual(pending["properties"]["kind"], "unresolved")
            self.assertEqual(shape(cell["geometry"]).intersection(shape(pending["geometry"])).area, 0)
            self.assertEqual(apply_reviews([target], ("changed imagery",)), ([target], {}))

    def test_street_gate_must_face_named_road_with_direct_access(self):
        road = MultiLineString([[(-15, 0), (15, 0)]])
        route = SimpleNamespace(road=road, neighbors=None)
        path = direct_approach(route, Point(1, 5), Point(4, 5))
        self.assertIsNotNone(path)
        self.assertIsNone(direct_approach(route, Point(1, 5), Point(1, 8)))
        route.neighbors = LineString([(4, -1), (4, 25)])
        self.assertIsNone(direct_approach(route, Point(1, 5), Point(4, 5)))

    def test_gate_is_used_once_and_can_only_reach_one_unassigned_home(self):
        path = LineString([(0, 5), (0, 25)])
        roof = box(-3, 9, 3, 19)
        self.assertEqual(assigned_target(path, {"pending": roof}, box(10, 10, 16, 19)), "pending")
        self.assertIsNone(assigned_target(path, {"pending": roof}, box(-3, 6, 3, 9)))
        first, second = box(-3, 9, 3, 15), box(-3, 15, 3, 21)
        self.assertEqual(match_outlines([mapping(first), mapping(second)], [path], lambda x, y: (x, y)), [])

    def test_street_review_keeps_actual_house_and_pending_counts_separate(self):
        bounds = (101.9, 2.7, 101.9 + 20 * METER, 2.7 + 16 * METER)
        target = {"type": "Feature", "geometry": mapping(box(*bounds)),
                  "properties": {"kind": "unresolved", "id": "street/pending-1", "rowId": "row"}}
        house = mapping(box(bounds[0], bounds[1], bounds[0] + 8 * METER, bounds[3]))
        with tempfile.TemporaryDirectory() as tmp, patch("satellite_vision.REVIEWS", Path(tmp)):
            path = street_review_path(("imagery",), target)
            path.parent.mkdir()
            data = {"reading": {"count": 1}, "outlines": [house], "pairedViews": True}
            path.write_text(json.dumps(data))
            self.assertEqual(apply_reviews([target], ("imagery",))[0], [target])
            path.write_text(json.dumps({**data, "frontWallCheck": True, "confirmedHomes": 1}))
            (cell, pending), summary = apply_reviews([target], ("imagery",))
            self.assertTrue(cell["properties"]["frontageChecked"])
            self.assertEqual(pending["properties"]["kind"], "unresolved")
            self.assertEqual(summary, {"streetReviewed": 1, "streetViewed": 1, "streetRefined": 1})
