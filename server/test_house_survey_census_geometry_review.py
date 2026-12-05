from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
from shapely.geometry import LineString, Polygon, mapping

from house_survey_camera import frame_measured_gate, matches_gate_span, measured_gate_frame, photo_gate_posts
from house_survey_census import measured_opening, reviewed_plan, solve_segment
from house_survey_census_score import divider_matches, score
from house_survey_fixture import coords, rectangle
from house_survey_frontage import gate_opening
from house_survey_google import SurveyError
from house_survey_store import SurveyStore
from test_house_survey_census import scenario


class CensusGeometryReviewTest(unittest.TestCase):
    def test_shared_pillar_preserves_both_recessed_gates_at_final_reconciliation(self):
        geo, _, row, views, outcome = scenario()
        first, second = outcome["homes"][:2]
        first["rightDivider"] = second["leftDivider"] = [[250, 1000], [385, 650], [285, 0]]
        shared = row.left + .25 * (row.right - row.left)
        depth = row.front + .36 * (row.back - row.front)
        openings = [(shared - 4.2, shared, depth, []), (shared, shared + 4.2, depth + .2, [])]
        with patch("house_survey_census.measured_opening", side_effect=openings):
            result = solve_segment(row, {"homes": [first, second]}, views)
        homes, _, _ = reviewed_plan(geo, coords(0, 13), ([], [], []), [(row, result)])
        self.assertEqual(len(homes), 2)
        a, b = (geo.polygon(home) for home in homes)
        self.assertLess(a.intersection(b).area, .015)
        for home in homes:
            self.assertAlmostEqual(geo.local(LineString(home["frontage"])).length, 4.2, places=2)

    def test_two_gates_on_one_panorama_cannot_share_a_first_photo_or_post_span(self):
        pose = {"pano": "same", "heading": 0, "pitch": -3, "fov": 100}
        left = {"pose": pose, "leftPost": [275, 598], "rightPost": [475, 606]}
        right = {"pose": pose, "leftPost": [475, 606], "rightPost": [683, 599]}
        self.assertFalse(matches_gate_span([275, 400, 683, 606], measured_gate_frame(right, pose)))
        shot_a, _ = frame_measured_gate(left, pose, None)
        shot_b, box_b = frame_measured_gate(right, shot_a, measured_gate_frame(left, shot_a))
        self.assertNotEqual(shot_a["heading"], shot_b["heading"])
        self.assertLess(box_b[0], 350)
        self.assertGreater(box_b[2], 650)
        self.assertIsNotNone(photo_gate_posts(right, shot_b))

    def test_extended_entrance_preserves_divider_bend_at_satellite_depth(self):
        geo, _, row, views, outcome = scenario()
        first = outcome["homes"][0]
        first["leftDivider"] = [[0, 1000], [55, 450], [0, 0]]
        left = row.left + 2
        opening = (left, left + 3, row.front - 4, [{"sha256": "first"}])
        with patch("house_survey_census.measured_opening", return_value=opening):
            result = solve_segment(row, {"homes": [first]}, views)

        (home,) = result["houses"]
        bend = row.point(
            row.left + 0.055 * (row.right - row.left),
            row.front + 0.55 * (row.back - row.front),
        )
        self.assertLess(geo.polygon(home).boundary.distance(bend), 0.002)

    def test_two_close_narrow_gates_with_distinct_openings_are_retained(self):
        _, _, row, views, outcome = scenario()
        first, second = outcome["homes"][:2]
        # The first opening ends where the second begins, at their shared post.
        shared = row.left + 0.25 * (row.right - row.left)
        openings = [
            (shared - 2.1, shared, row.front, [{"sha256": "first"}]),
            (shared, shared + 2.1, row.front, [{"sha256": "second"}]),
        ]
        with patch("house_survey_census.measured_opening", side_effect=openings):
            result = solve_segment(row, {"homes": [first, second]}, views)

        self.assertEqual(len(result["houses"]), 2)
        self.assertEqual(result["unlocated"], 0)

    def test_a_roof_outside_the_selection_does_not_inherit_a_divider_cell_anchor(self):
        _, _, row, views, outcome = scenario(rectangle(-1, 10, 7, 23))
        first = outcome["homes"][0]
        # The divider leaves this roof witness out of the proposed cell, but
        # falling back to a point in the cell would move it into the selection.
        first["roofPoint"] = [310, 400]
        result = solve_segment(row, {"homes": [first]}, views)
        self.assertFalse(result["houses"])

    def test_inside_gate_and_parcel_anchor_survive_an_outside_roof_off_its_cell(self):
        _, _, row, views, outcome = scenario(rectangle(-1, 5, 7, 23))
        first = outcome["homes"][0]
        first["roofPoint"] = [310, 400]
        result = solve_segment(row, {"homes": [first]}, views)
        self.assertEqual(len(result["houses"]), 1)

    def test_genuine_outside_roof_is_excluded_even_when_the_gate_is_inside(self):
        _, _, row, views, outcome = scenario(rectangle(-1, 5, 7, 23))
        first = outcome["homes"][0]
        outside_on_parcel = {
            **first,
            "roofPoint": [310, 400],
            "rightDivider": [[400, 1000], [400, 0]],
        }
        outside_far_off_parcel = {**first, "roofPoint": [450, 400]}
        for home in (outside_on_parcel, outside_far_off_parcel):
            with self.subTest(home=home["roofPoint"]):
                result = solve_segment(row, {"homes": [home]}, views)
                self.assertFalse(result["houses"])

    def test_a_shared_divider_counts_once_when_the_house_edges_stop_at_different_depths(self):
        geo, *_ = scenario()
        houses = [
            {"geometry": rectangle(0, 0, 6, 12)},
            {"geometry": rectangle(6, 2, 12, 14)},
        ]
        trace = LineString([geo.local_point(coords(6, y)) for y in (3, 11)])
        self.assertEqual(divider_matches(geo, houses, [trace, trace])["within2m"], 1)

    def test_row_satellite_distinguishes_missing_from_invalid_imagery(self):
        _, _, row, _, _ = scenario()
        provider = SimpleNamespace(map_key="map-key", request=lambda *args, **kwargs: None)
        self.assertIsNone(row.satellite(provider))
        for raw in (b"", b"not an image"):
            with self.subTest(raw=raw):
                provider.request = lambda *args, **kwargs: raw
                with self.assertRaises(SurveyError) as raised:
                    row.satellite(provider)
                self.assertEqual(raised.exception.code, "invalid_image")

        for size in (640, 1280):
            with self.subTest(size=size), BytesIO() as buffer:
                with Image.new("RGB", (size, size)) as source:
                    source.save(buffer, format="PNG")
                provider.request = lambda *args, **kwargs: buffer.getvalue()
                if size == 640:
                    with self.assertRaises(SurveyError) as raised:
                        row.satellite(provider)
                    self.assertEqual(raised.exception.code, "invalid_image")
                else:
                    with row.satellite(provider) as image:
                        self.assertEqual(image.size, (1000, 380))

    def test_scoring_rejects_unfinished_census_instead_of_reporting_zero_gates(self):
        geo, *_ = scenario()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            database = root / "survey.sqlite3"
            store = SurveyStore(database, root / "evidence")
            run = store.create("score-incomplete-run", "google", geo.area.__geo_interface__, coords(0, 11), preview=True)
            with patch("house_survey_census_score.roads_at", return_value={"3": None}):
                with self.assertRaisesRegex(ValueError, "still in progress"):
                    score(root, database, run, "3", None)

    def test_divider_scoring_keeps_a_short_right_angle_step_in_one_connected_side(self):
        geo, *_ = scenario()
        outline = Polygon([(0, 0), (0, 5), (1.2, 5), (1.2, 10), (8, 10), (8, 0)])
        houses = [{"geometry": mapping(geo.geographic(outline))}]
        trace = LineString([(0, 0), (0, 10)])
        self.assertEqual(divider_matches(geo, houses, [trace])["within2m"], 1)

    def test_part_of_satellite_candidate_outside_checked_territory_remains_a_gap(self):
        geo, _, row, views, outcome = scenario(rectangle(-1, 5, 36, 25))
        single = {
            **outcome["homes"][0],
            "rightDivider": [[1000, 1000], [1000, 0]],
            "roofPoint": [500, 500],
        }
        result = solve_segment(row, {"homes": [single], "complete": True}, views)
        self.assertTrue(result["complete"])
        (home,) = result["houses"]
        partial = {**home, "id": "satellite", "geometry": rectangle(18, 6, 35, 24)}

        _, gaps, _ = reviewed_plan(geo, coords(0, 13), ([partial], [], []), [(row, result)])

        point = geo.local_point(coords(30, 12))
        self.assertTrue(any(geo.polygon(gap).covers(point) for gap in gaps))

    def test_invalid_gatepost_pixels_are_rejected_and_other_observations_survive(self):
        _, _, row, views, outcome = scenario()
        valid = outcome["homes"][0]["views"][0]
        for post in ([-1, 720], [200, 1001], [False, 720], [float("nan"), 720], [200]):
            with self.subTest(post=post):
                invalid = {**valid, "leftPost": post}
                with self.assertRaisesRegex(ValueError, "within the image"):
                    gate_opening(row, {"views": [invalid]}, views)
                self.assertEqual(
                    measured_opening(row, {"views": [invalid, valid]}, views),
                    measured_opening(row, {"views": [valid]}, views),
                )

    def test_contained_gaps_are_removed_only_when_their_evidence_is_identical(self):
        geo, _, _, _, _ = scenario()
        patch = {"issue": "uncertain_outline", "reason": "Hidden wall"}
        small = rectangle(3, 8, 10, 14)
        large = rectangle(2, 7, 11, 15)
        candidates = [
            {**patch, "geometry": small},
            {**patch, "geometry": large},
            {**patch, "geometry": small, "reason": "No imagery"},
            {**patch, "geometry": large, "reason": "Blocked gate"},
        ]
        _, gaps, _ = reviewed_plan(geo, coords(0, 13), ([], candidates, []), [])

        self.assertEqual([gap["reason"] for gap in gaps], ["Hidden wall", "No imagery", "Blocked gate"])
        self.assertEqual(len({gap["id"] for gap in gaps}), 3)
        self.assertAlmostEqual(geo.polygon(gaps[0]).area, geo.polygon(candidates[1]).area)
