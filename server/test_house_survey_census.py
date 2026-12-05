import tempfile
import unittest
from pathlib import Path

from house_survey import SurveyService
from house_survey_census import (
    add_frontage_observations,
    measured_opening,
    retained_frontage,
    reviewed_plan,
    segments,
    solve_segment,
    uncovered_frontages,
)
from house_survey_census_score import divider_matches
from house_survey_fixture import ROAD, coords, rectangle
from house_survey_geometry import SurveyGeometry
from house_survey_store import SurveyStore
from shapely.geometry import LineString, Point, Polygon, mapping, shape


def scenario(selection=None):
    from test_house_survey_frontage import FrontageReviewTest

    sample = FrontageReviewTest()
    sample.setUp()
    selection = selection or rectangle(-1, 5, 25, 25)
    geo = SurveyGeometry(shape(selection))
    inventory = [
        {"censusRow": True, "geometry": rectangle(0, 6, 24, 24), "road": ROAD},
        {"censusInventory": 1},
    ]
    (row,) = segments(geo, inventory)
    houses = []
    for i, h in enumerate(sample.result["homes"]):
        lo, hi = (0, 250, 500)[i], h["rightFront"]
        houses.append(
            {
                **h,
                "leftDivider": [[lo, 1000], [lo, 0]],
                "rightDivider": [[hi, 1000], [hi, 0]],
                "rearVisible": i != 1,
                "roofPoint": [(lo + hi) / 2, 400],
            }
        )
    return geo, inventory, row, sample.views, {"complete": True, "homes": houses}


class CensusTest(unittest.TestCase):
    def test_minor_neighbor_overlap_preserves_measured_center_without_moving_the_gate(
        self,
    ):
        gate = LineString([(0, 0), (6, 0)])
        house = Polygon([(1.7, -1), (8, -1), (8, 12), (1.7, 12)])
        anchor = Point(4, 5)
        usable = retained_frontage(house, gate, anchor)
        self.assertTrue(house.covers(usable))
        self.assertEqual(usable.interpolate(0.5, normalized=True), Point(3, 0))
        self.assertIsNone(retained_frontage(house, gate, Point(-2, 3)))
        cut_through_gate = Polygon([(3.2, -1), (8, -1), (8, 12), (3.2, 12)])
        self.assertIsNone(retained_frontage(cut_through_gate, gate, anchor))

    def test_divider_scoring_follows_one_connected_side_across_vertices(self):
        geo, *_ = scenario()
        reference = LineString([(0, 0), (0, 10)])

        # The polygon starts halfway along the wall and records a small bend.
        def house(points):
            return {"geometry": mapping(geo.geographic(Polygon(points)))}

        single = house([(0.2, 5), (0, 10), (8, 10), (8, 0), (0, 0)])
        score = divider_matches(geo, [single], [reference, reference])
        self.assertEqual(score, {"sample": 2, "within2m": 1})
        lower = house([(0, 0), (0, 4), (8, 4), (8, 0)])
        upper = house([(0, 6), (0, 10), (8, 10), (8, 6)])
        self.assertEqual(
            divider_matches(geo, [lower, upper], [reference])["within2m"], 0
        )

    def test_gap_recheck_only_accepts_a_witnessed_gate_in_the_missing_interval(self):
        _, _, row, views, outcome = scenario()
        first, missing, last = outcome["homes"]
        initial = {**outcome, "homes": [first, last]}
        located = solve_segment(row, initial, views)
        ranges = uncovered_frontages(row, located)
        self.assertEqual(len(ranges), 1)
        self.assertEqual(
            add_frontage_observations(initial, {"homes": []}, ranges)["homes"],
            [first, last],
        )
        checked = add_frontage_observations(
            initial, {"homes": [first, missing, last]}, ranges
        )
        self.assertEqual(checked["homes"], [first, last, missing])
        resolved = solve_segment(row, checked, views)
        self.assertEqual(len(resolved["houses"]), 3)
        self.assertFalse(uncovered_frontages(row, resolved))

    def test_adjacent_window_recovers_a_missed_gate_and_deduplicates_shared_photos(
        self,
    ):
        geo, _, row, views, outcome = scenario()
        row.owner_left = (row.left + row.right) / 2
        result = solve_segment(row, outcome, views)
        self.assertGreater(len(result["overlapHouses"]), 0)
        adjacent = {
            **result,
            "houses": result["overlapHouses"][:1],
            "overlapHouses": [],
        }
        plan = reviewed_plan(
            geo, coords(0, 13), ([], [], []), [(row, result), (row, adjacent)]
        )
        self.assertEqual(len(plan[0]), 3)
        self.assertEqual(len({h["id"] for h in plan[0]}), 3)

    def test_camera_track_registration_keeps_the_observed_gate_geographic(self):
        geo, _, row, views, outcome = scenario()
        from shapely.affinity import translate

        measurement = measured_opening(row, outcome["homes"][0], views)
        original = row.point((measurement[0] + measurement[1]) / 2, measurement[2])
        offset = 6.5
        row.road = translate(row.road, xoff=row.n[0] * offset, yoff=row.n[1] * offset)
        row.scope = translate(row.scope, xoff=row.n[0] * offset, yoff=row.n[1] * offset)
        row.front += offset
        row.back += offset
        solved = solve_segment(row, outcome, views)
        boundary = solved["houses"][0]["gateBoundary"]
        self.assertAlmostEqual(row.street_shift, offset, delta=0.1)
        self.assertLess(geo.local_point(boundary["point"]).distance(original), 0.05)
        self.assertAlmostEqual(
            geo.local_point(boundary["mapPoint"]).distance(original), offset, delta=0.1
        )
        camera_footprint, _, front, _, _ = geo.target(solved["houses"][0])
        self.assertTrue(camera_footprint.buffer(1.5).covers(front))

    def test_visible_gate_survives_an_inaccurate_satellite_divider(self):
        _, _, row, views, outcome = scenario()
        outcome["homes"][0]["leftDivider"] = [[195, 1000], [10, 0]]
        solved = solve_segment(row, outcome, views)
        gate = next(h for h in solved["houses"] if h["gateBoundary"]["cue"] == "1")
        self.assertTrue(gate["gateBoundary"]["uncertainEdges"])
        self.assertEqual(len(solved["houses"]), 3)

    def test_recessed_gate_survives_a_bend_in_the_roof_divider(self):
        geo, _, row, views, outcome = scenario()
        first = outcome["homes"][0]
        # Move the street edge toward the road. The gate now sits behind a
        # supposed wall bend which would cut through its two measured posts.
        row.front -= 4
        first["leftDivider"] = [[0, 1000], [190, 780], [0, 300], [0, 0]]
        result = solve_segment(row, {"homes": [first]}, views)
        self.assertEqual(len(result["houses"]), 1)
        home = result["houses"][0]
        _, _, frontage, _, _ = geo.target(home)
        self.assertTrue(geo.polygon(home).buffer(0.1).covers(frontage))
        self.assertTrue(home["gateBoundary"]["uncertainEdges"])

    def test_blank_tile_and_gate_outside_selection(self):
        geo, inventory, row, views, outcome = scenario(rectangle(-1, 11, 25, 23))
        self.assertEqual(geo.plan(inventory, coords(0, 13))[0], [])
        solved = solve_segment(row, outcome, views)
        self.assertEqual(len(solved["houses"]), 3)
        for h in solved["houses"]:
            self.assertTrue(
                geo.area.covers(Point(h["anchor"]["lng"], h["anchor"]["lat"]))
            )
            self.assertFalse(
                geo.area.covers(
                    Point(
                        h["gateBoundary"]["point"]["lng"],
                        h["gateBoundary"]["point"]["lat"],
                    )
                )
            )
        self.assertTrue(solved["houses"][1]["gateBoundary"]["uncertainEdges"])
        self.assertFalse(solved["houses"][0]["gateBoundary"]["uncertainEdges"])
        homes, _, _ = reviewed_plan(geo, coords(0, 13), ([], [], []), [(row, solved)])
        self.assertEqual(len(homes), 3)
        self.assertLess(
            geo.polygon(homes[0]).intersection(geo.polygon(homes[1])).area, 0.05
        )

    def test_bad_post_and_shared_pillar_do_not_discard_neighbors(self):
        _, _, row, views, outcome = scenario()
        h = outcome["homes"][0]
        h["views"] += [dict(h["views"][0])]
        self.assertEqual(len(measured_opening(row, h, views)[-1]), 1)
        outcome["homes"][2]["views"][0]["view"] = 88
        solved = solve_segment(row, outcome, views)
        self.assertEqual(
            [h["gateBoundary"]["cue"] for h in solved["houses"]], ["1", "2"]
        )
        self.assertFalse(solved["complete"])
        self.assertEqual(solved["unlocated"], 1)

    def test_corner_gate_count_overrides_two_roof_units(self):
        geo, _, row, views, outcome = scenario()
        single = {
            **outcome["homes"][0],
            "rightDivider": [[1000, 1000], [1000, 0]],
            "roofPoint": [500, 500],
        }
        solved = solve_segment(row, {"complete": True, "homes": [single]}, views)
        prior = [
            {
                **solved["houses"][0],
                "id": str(i),
                "geometry": rectangle(i * 12, 6, (i + 1) * 12, 24),
            }
            for i in range(2)
        ]
        homes, _, _ = reviewed_plan(
            geo, coords(0, 13), (prior, [], []), [(row, solved)]
        )
        self.assertEqual(len(homes), 1)
        self.assertAlmostEqual(geo.polygon(homes[0]).area, row.scope.area, delta=0.1)

    def test_resume_partial_progress_and_evidence_after_refresh(self):
        geo, items, _, views, outcome = scenario()

        class Offline:
            def partition(self, area):
                return [0]

            def outlines(self, tile):
                return items

            def frontage_views(self, segment):
                return list(views)

            def frontage_overhead(self, segment):
                return None

            def census_segment(self, *_):
                return outcome

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = SurveyStore(root / "db", root / "evidence")
            run = store.create(
                "census-test-001",
                "google",
                geo.area.__geo_interface__,
                coords(0, 11),
                preview=True,
            )
            lease, owner = store.claim()
            provider = Offline()
            for _ in range(2):
                SurveyService(store).partition(lease, owner, geo, provider)
            interim = store.snapshot(run)["partition"]
            self.assertEqual(interim["segments"], {"total": 1, "done": 1})
            self.assertEqual(len(interim["outlines"]), 3)
            reopened = SurveyStore(root / "db", root / "evidence")
            SurveyService(reopened).partition(lease, owner, geo, provider)
            saved = reopened.snapshot(run)
            self.assertEqual(saved["state"], "outlined")
            self.assertEqual(
                {h["id"] for h in saved["houses"]},
                {h["id"] for h in interim["outlines"]},
            )
            bounds = saved["houses"][0]["gateBoundary"]
            self.assertEqual(
                reopened.frontage_photo(bounds["run"], bounds["views"][0]["sha256"]),
                b"1",
            )
