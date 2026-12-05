import base64
import io
import json
import os
import unittest
from threading import Barrier
from time import monotonic
from types import SimpleNamespace
from urllib.error import URLError
from unittest.mock import patch

from PIL import Image, ImageDraw
from shapely import transform
from shapely.affinity import rotate
from shapely.geometry import LineString, MultiLineString, Point, Polygon, box, mapping, shape

from addresses import candidates, read_number
from facade_index import project_road
from frontage import METERS_PER_DEGREE
from house_number_vision import (VisionError, evidence_region, open_photo, outlined_region, read_inscription_views,
                                 recognize_house_numbers, recognize_numbers)


class HouseLocationTests(unittest.TestCase):
    def setUp(self):
        self.feature = {"geometry": mapping(box(
            self.point(-1, -1)[0], self.point(-1, -1)[1],
            self.point(25, 9)[0], self.point(25, 9)[1],
        ))}

    def point(self, east, north):
        return 101.934 + east / METERS_PER_DEGREE, 2.7606 + north / METERS_PER_DEGREE

    def building(self, identity, west, east):
        return {"id": identity, "geometry": mapping(box(*self.point(west, 0), *self.point(east, 8)))}

    def road(self, west, east, north, name="Jalan Desa Temiang 2"):
        return {"geometry": mapping(LineString([self.point(west, north), self.point(east, north)])),
                "properties": {"subtype": "road", "class": "residential", "names": {"primary": name}}}

    def locate(self, buildings, roads):
        with patch("map_range.capture_versions", return_value=()), \
                patch("addresses.selection_features", side_effect=lambda _, kind: buildings if kind == "building" else roads):
            return candidates(self.feature)

    def test_drawn_polygon_uses_the_satellite_divisions_within_its_actual_edges(self):
        street = "Jalan Desa Temiang 3"
        area = Polygon([self.point(x, y) for x, y in [(0, 0), (25, 0), (25, 14), (13, 5), (0, 14)]])
        houses = [self.building("west", 1, 7), self.building("east", 18, 24)]
        houses.append({"id": "outside-notch", "geometry": mapping(box(*self.point(11, 8), *self.point(15, 13)))})
        pending = {"id": "shared-roof", "geometry": mapping(box(*self.point(17, 11), *self.point(24, 14)))}
        features = [{**part, "properties": {"id": part["id"], "street": street, "estimated": True,
                     "kind": "house" if part is not pending else "unresolved"}} for part in [*houses, pending]]
        roads = {street: MultiLineString([[self.point(-5, -5), self.point(13, -6), self.point(30, -4)]])}
        _, project, _, _ = project_road(roads[street], [])
        extent = transform(area, project, interleaved=False)
        snapshot = (roads, {}, extent, extent, None, {street: features}, [], project)
        with (patch("map_range.capture_versions", return_value=("capture",)),
              patch("map_range.satellite_inventory", return_value=snapshot),
              patch("map_range.apply_reviews", side_effect=lambda parts, _: (parts, {})),
              patch("addresses.selection_features", return_value=[]) as legacy):
            result = candidates({"geometry": mapping(area)})

        self.assertEqual([home["id"] for home in result["candidates"]], ["west", "east"])
        self.assertEqual(result["frontage"]["name"], street)
        self.assertEqual(result["frontage"]["status"], "matched")
        self.assertEqual(len(result["frontage"]["path"]), 3)
        self.assertTrue(all(area.covers(Point(home["coordinates"])) for home in result["candidates"]))
        self.assertEqual([shape(outline["geometry"]) for outline in result["footprints"]],
                         [shape(house["geometry"]) for house in houses[:2]])
        section, = result["satellite"]["unresolved"]
        self.assertTrue(shape(section["geometry"]).equals(area.intersection(shape(pending["geometry"]))))
        self.assertEqual(result["satellite"]["coverage"], 1)
        legacy.assert_not_called()

    def test_temiang_selection_finds_frontage_without_roofs_or_remote_service(self):
        # Row south of Jalan Desa Temiang 2, including its junction with a perpendicular road.
        ring = [(101.934146, 2.760509), (101.934081, 2.760293),
                (101.935021, 2.760061), (101.935065, 2.760275)]
        selection = {"geometry": mapping(Polygon(ring))}
        def road_outage(_, layer):
            if layer == "building":
                return []
            raise OSError("road service unavailable")

        with patch("map_range.capture_versions", return_value=()), \
                patch("addresses.overture_features", side_effect=road_outage) as remote:
            result = candidates(selection)
        self.assertEqual(result["frontage"]["status"], "matched")
        self.assertEqual(result["frontage"]["name"], "Jalan Desa Temiang 2")
        self.assertEqual(result["frontage"]["source"], "OpenStreetMap")
        self.assertGreaterEqual(len(result["frontage"]["path"]), 2)
        self.assertEqual(result["footprintCount"], 0)
        self.assertTrue(result["needsCount"])
        remote.assert_not_called()

    def test_selection_outside_local_inventory_still_queries_map_data(self):
        selection = {"geometry": mapping(box(101.916, 2.75, 101.917, 2.7502))}
        with patch("addresses.overture_features", return_value=[]) as remote:
            result = candidates(selection)
        self.assertCountEqual([call.args[1] for call in remote.call_args_list], ["building", "segment"])
        self.assertEqual(result["frontage"]["status"], "none")

    def test_positions_each_house_on_its_frontage_with_the_road_outside_the_selection(self):
        buildings = [self.building(str(i), 6 * i, 6 * (i + 1)) for i in range(4)]
        roads = [self.road(-5, 12, -6), self.road(12, 35, -6)]
        result = self.locate(buildings, roads)
        self.assertEqual(result["frontage"]["name"], "Jalan Desa Temiang 2")
        self.assertEqual(len(result["candidates"]), 4)
        self.assertFalse(result["needsCount"])
        for i, house in enumerate(result["candidates"]):
            lng, lat = house["coordinates"]
            self.assertAlmostEqual(lng, self.point(6 * i + 3, 0)[0])
            self.assertAlmostEqual(lat, self.point(0, 0)[1])
            self.assertAlmostEqual(house["roadPoint"][1], self.point(0, -6)[1])

    def test_unnamed_perpendicular_spur_preserves_each_home_frontage(self):
        buildings = [self.building(str(i), 6 * i, 6 * (i + 1)) for i in range(4)]
        roads = [self.road(-5, 12, -6, ""), self.road(12, 35, -6, "")]
        spur = self.road(12, 13, -6, "")
        spur["geometry"] = mapping(LineString([self.point(12, -6), self.point(12, -30)]))

        result = self.locate(buildings, [*roads, spur])
        self.assertEqual(result["frontage"]["status"], "matched")
        self.assertEqual(len(result["candidates"]), 4)
        for i, house in enumerate(result["candidates"]):
            self.assertAlmostEqual(house["roadPoint"][0], self.point(6 * i + 3, -6)[0])
            self.assertAlmostEqual(house["roadPoint"][1], self.point(0, -6)[1])

    def test_road_download_failure_preserves_buildings_and_marks_frontage_retryable(self):
        buildings = [self.building("west", 0, 6), self.building("east", 6, 12)]

        def download(_, kind):
            if kind == "segment":
                raise OSError("temporarily unavailable")
            return buildings

        with (patch("map_range.capture_versions", return_value=()),
              patch("addresses.selection_features", side_effect=download), self.assertLogs("addresses", level="WARNING")):
            result = candidates(self.feature)
        self.assertEqual(result["frontage"], {"status": "unavailable"})
        self.assertEqual({house["id"] for house in result["candidates"]}, {"west", "east"})

    def test_combined_footprints_do_not_become_two_independent_homes(self):
        result = self.locate([self.building("west", 0, 12), self.building("east", 12, 24)],
                             [self.road(-5, 35, -6)])
        self.assertEqual(result["footprintCount"], 2)
        self.assertTrue(result["needsCount"])
        self.assertEqual(result["candidates"], [])
        self.assertEqual(result["frontage"]["status"], "matched")
        self.assertEqual([outline["id"] for outline in result["footprints"]], ["west", "east"])

    def test_fills_bounded_gaps_with_estimated_house_shapes_on_one_frontage(self):
        partial = self.building("west", 0, 6)
        partial["geometry"] = mapping(box(*self.point(0, 0), *self.point(6, 5)))
        result = self.locate([partial, self.building("east", 18, 24)], [self.road(-5, 35, -6)])
        estimates = [outline for outline in result["footprints"] if outline.get("estimated")]
        estimated_houses = [house for house in result["candidates"] if house.get("estimated")]
        self.assertEqual(len(result["candidates"]), 4)
        self.assertEqual(len(estimates), 2)
        self.assertEqual(result["footprintCount"], 2)
        self.assertTrue(result["needsCount"])
        area = shape(self.feature["geometry"]).buffer(1e-10)
        for index, (estimate, house) in enumerate(zip(estimates, estimated_houses, strict=True)):
            geometry = shape(estimate["geometry"])
            self.assertEqual(estimate["id"], house["id"])
            self.assertTrue(area.covers(geometry))
            self.assertTrue(geometry.buffer(1e-10).covers(Point(house["coordinates"])))
            self.assertAlmostEqual(estimate["anchor"][0], self.point(9 + index * 6, 4)[0])
            self.assertAlmostEqual(estimate["anchor"][1], self.point(0, 4)[1])
            self.assertAlmostEqual(house["roadPoint"][1], self.point(0, -6)[1])

    def test_leaves_gaps_without_one_matched_road_unestimated(self):
        result = self.locate([self.building("west", 0, 6), self.building("east", 18, 24)],
                             [self.road(-5, 35, -6), self.road(-5, 35, 14, 'Back Street')])
        self.assertEqual(result["frontage"]["status"], "ambiguous")
        self.assertEqual(len(result["candidates"]), 2)
        self.assertTrue(all(not outline.get("estimated") for outline in result["footprints"]))

    def test_fills_an_entire_row_from_sparse_front_and_rear_fragments(self):
        self.feature["geometry"] = mapping(box(*self.point(-.7, -1), *self.point(108.7, 18)))
        fragments = [
            ("west-rear", 6, 9, 12, 17), ("west-1", 12, 0, 18, 5), ("west-2", 18, 0, 24, 6),
            ("east-front", 90, 0, 96, 7), ("east-rear", 89.5, 8, 96.5, 16),
        ]
        buildings = [{"id": identity, "geometry": mapping(box(*self.point(left, front), *self.point(right, rear)))}
                     for identity, left, front, right, rear in fragments]
        result = self.locate(buildings, [self.road(-10, 120, -6)])
        self.assertEqual(result["footprintCount"], 5)
        self.assertTrue(result["estimatedRow"])
        self.assertTrue(result["needsCount"])
        self.assertEqual(len(result["candidates"]), 18)
        self.assertEqual(len(result["footprints"]), 18)
        self.assertEqual(len({tuple(house["coordinates"]) for house in result["candidates"]}), 18)
        self.assertEqual(next(f for f in result["footprints"] if f["id"] == 'east-front')["sourceIds"], ['east-front', 'east-rear'])
        east = next(house for house in result["candidates"] if house["id"] == "east-front")
        self.assertEqual(east["sourceRoof"]["geometry"], next(roof["geometry"] for roof in buildings if roof["id"] == "east-front"))
        self.assertFalse(east["sourceRoof"].get("estimated", False))
        for actual, expected in zip(east["roofAnchor"], self.point(93, 3.5), strict=True):
            self.assertAlmostEqual(actual, expected)
        self.assertTrue(all("roofAnchor" not in house for house in result["candidates"] if not house["sourceIds"]))
        area = shape(self.feature["geometry"]).buffer(1e-10)
        for house, outline in zip(result["candidates"], result["footprints"], strict=True):
            self.assertEqual(house["id"], outline["id"])
            self.assertTrue(outline["estimated"])
            self.assertTrue(area.covers(shape(outline["geometry"])))

    def test_does_not_infer_a_whole_row_without_observed_adjacent_spacing(self):
        self.feature["geometry"] = mapping(box(*self.point(-.7, -1), *self.point(108.7, 18)))
        buildings = [self.building(str(west), west, west + 6) for west in (12, 54, 90)]
        result = self.locate(buildings, [self.road(-10, 120, -6)])
        self.assertFalse(result["estimatedRow"])

    def test_tapered_row_ends_need_room_for_a_home_or_a_mapped_roof(self):
        outline = Polygon([self.point(x, y) for x, y in (
            (2.9, -1), (6, -1), (6, 2.3), (11.8, 2.3), (11.8, -1),
            (96.2, -1), (96.2, 2.3), (102, 2.3), (102, -1), (104.9, -1),
            (108.6, 18), (-.6, 18),
        )])
        self.feature["geometry"] = mapping(outline)
        buildings = [self.building(str(west), west, west + 6) for west in (12, 18, 90)]
        roads = [self.road(-10, 120, -6)]

        result = self.locate(buildings, roads)
        self.assertTrue(result["estimatedRow"])
        self.assertTrue(result["needsCount"])
        self.assertEqual(len(result["candidates"]), 16)
        self.assertEqual(len(result["footprints"]), 16)

        mapped_corner = self.building("mapped-corner", 0, 6)
        with_corner = self.locate([mapped_corner, *buildings], roads)
        self.assertTrue(with_corner["estimatedRow"])
        self.assertEqual(len(with_corner["candidates"]), 17)
        self.assertEqual(with_corner["candidates"][0]["id"], "mapped-corner")

    def test_tapered_row_keeps_a_mapped_end_house_outside_the_fitted_depth(self):
        selection = Polygon([self.point(x, y) for x, y in ((-1, -1), (63, -1), (63, 14), (15, 14))])
        self.feature["geometry"] = mapping(selection)
        mapped = [self.building(str(x), x - 3, x + 3) for x in (10, 16, 52, 58)]
        for width in (6, 3.5):
            with self.subTest(width=width):
                end_roof = {"id": "shallow-end", "geometry": mapping(box(*self.point(1, 0), *self.point(1 + width, 4)))}
                result = self.locate([end_roof, *mapped], [self.road(-10, 70, -6)])
                self.assertTrue(result["estimatedRow"])
                self.assertEqual(len(result["candidates"]), 10)
                self.assertEqual(len(result["footprints"]), 10)
                end = next(house for house in result["candidates"] if house["id"] == end_roof["id"])
                outline = next(outline for outline in result["footprints"] if outline["id"] == end_roof["id"])
                self.assertFalse(end.get("estimated", False))
                self.assertTrue(selection.covers(Point(end["coordinates"])))
                self.assertTrue(shape(outline["geometry"]).equals(shape(end_roof["geometry"])))

    def test_a_mapped_narrow_house_replaces_an_estimate_in_its_cell(self):
        self.feature["geometry"] = mapping(box(*self.point(-.7, -1), *self.point(108.7, 15)))
        mapped = [self.building(str(west), west, west + 6) for west in (12, 18, 90)]
        narrow = self.building("narrow", 42.5, 46)
        result = self.locate([narrow, *mapped], [self.road(-10, 120, -6)])
        self.assertTrue(result["estimatedRow"])
        self.assertEqual(len(result["candidates"]), 18)
        self.assertEqual(len(result["footprints"]), 18)
        houses = [house for house in result["candidates"] if house["id"] == "narrow"]
        self.assertEqual(len(houses), 1)
        self.assertFalse(houses[0].get("estimated", False))
        narrow_outline = shape(narrow["geometry"])
        self.assertTrue(all(shape(outline["geometry"]).intersection(narrow_outline).area == 0
                            for outline in result["footprints"] if outline.get("estimated")))

    def test_adjacent_mapped_houses_are_not_combined_in_one_fitted_cell(self):
        self.feature["geometry"] = mapping(box(*self.point(-.7, -1), *self.point(112.5, 14)))
        roofs = [self.building(identity, west, east) for identity, west, east in (
            ('12', 12, 20), ('20', 20, 28), ('narrow-a', 43.8, 48), ('narrow-b', 48, 52.2), ('92', 92, 100),
        )]
        result = self.locate(roofs, [self.road(-10, 120, -6)])
        houses = {house["id"]: house for house in result["candidates"]}
        outlines = {outline["id"] for outline in result["footprints"]}
        self.assertFalse(result["estimatedRow"])
        for identity in ('narrow-a', 'narrow-b'):
            self.assertIn(identity, outlines)
            self.assertFalse(houses[identity].get("estimated", False))
        self.assertNotEqual(houses['narrow-a']["coordinates"], houses['narrow-b']["coordinates"])

    def test_diagonal_row_can_be_estimated_when_selected_with_a_rectangular_drag(self):
        center = self.point(12, 4)
        selection = rotate(shape(self.feature["geometry"]), -14, origin=center)
        self.feature["geometry"] = mapping(selection.envelope)
        buildings = [self.building("west", 0, 6), self.building("east", 18, 24)]
        roads = [self.road(-10, 35, -6)]
        for feature in buildings + roads:
            feature["geometry"] = mapping(rotate(shape(feature["geometry"]), -14, origin=center))
        result = self.locate(buildings, roads)
        self.assertEqual(result["frontage"]["status"], "matched")
        self.assertEqual(sum(bool(house.get("estimated")) for house in result["candidates"]), 2)

    def test_steep_diagonal_rectangular_drag_matches_the_roof_row(self):
        center = self.point(21, 4)
        row = box(*self.point(-1, -1), *self.point(43, 12))
        for angle in (25, -45):
            with self.subTest(angle=angle):
                self.feature["geometry"] = mapping(rotate(row, angle, origin=center).envelope)
                buildings = [
                    {"id": str(i), "geometry": mapping(rotate(
                        box(*self.point(6 * i, 0), *self.point(6 * (i + 1), 11)), angle, origin=center))}
                    for i in range(7)
                ]
                road = self.road(-5, 47, -6)
                line = rotate(shape(road["geometry"]), angle, origin=center)
                road["geometry"] = mapping(line)
                result = self.locate(buildings, [road])
                self.assertEqual(result["frontage"]["status"], "matched")
                self.assertEqual(result["frontage"]["name"], "Jalan Desa Temiang 2")
                self.assertEqual(len(result["candidates"]), 7)
                for house in result["candidates"]:
                    self.assertLess(line.distance(Point(house["roadPoint"])), 1e-9)

                parallel = self.road(-5, 47, 17, "Back Street")
                parallel["geometry"] = mapping(rotate(shape(parallel["geometry"]), angle, origin=center))
                ambiguous = self.locate(buildings, [road, parallel])
                self.assertEqual(ambiguous["frontage"]["status"], "ambiguous")
                self.assertTrue(all("roadPoint" not in house for house in ambiguous["candidates"]))

    def test_diagonal_rectangular_drag_prefers_roof_aligned_street_to_closer_cross_road(self):
        center = self.point(36, 4)
        row = box(*self.point(-1, -1), *self.point(73, 9))
        area = rotate(row, 25, origin=center).envelope
        self.feature["geometry"] = mapping(area)
        buildings = [self.building(str(i), 6 * i, 6 * (i + 1)) for i in range(12)]
        frontage = self.road(-6, 78, -6)
        for feature in [*buildings, frontage]:
            feature["geometry"] = mapping(rotate(shape(feature["geometry"]), 25, origin=center))
        west, _, east, north = area.bounds
        cross_road = self.road(-6, 78, 0, "Cross Road")
        near_north = north + 4 / METERS_PER_DEGREE
        cross_road["geometry"] = mapping(LineString([(west, near_north), (east, near_north)]))

        result = self.locate(buildings, [frontage, cross_road])
        self.assertEqual(result["frontage"]["name"], "Jalan Desa Temiang 2")
        line = shape(frontage["geometry"])
        self.assertTrue(all(line.distance(Point(house["roadPoint"])) < 1e-9 for house in result["candidates"]))

    def test_footprint_keeps_the_full_outline_at_the_selection_boundary(self):
        building = self.building("a", 0, 6)
        building["geometry"] = mapping(box(*self.point(0, 0), *self.point(6, 12)))
        result = self.locate([building], [self.road(-5, 35, -6)])
        self.assertEqual(result["candidates"][0]["id"], "a")
        self.assertEqual(result["footprints"][0]["geometry"], building["geometry"])
        self.assertEqual(result["footprints"][0]["id"], "a")

    def test_clipping_the_front_of_a_measured_roof_does_not_move_its_gate(self):
        roofs = [self.building(str(index), index * 6, (index + 1) * 6) for index in range(4)]
        roads = [self.road(-5, 35, -6)]
        self.feature["geometry"] = mapping(box(*self.point(-1, 3), *self.point(25, 9)))
        cropped = self.locate(roofs, roads)
        self.assertEqual(cropped["frontage"]["status"], "matched")
        self.assertEqual(cropped["candidates"], [])
        self.assertEqual([item["geometry"] for item in cropped["footprints"]], [item["geometry"] for item in roofs])
        self.feature["geometry"] = mapping(box(*self.point(-1, -1), *self.point(25, 6)))
        restored = self.locate(roofs, roads)
        self.assertEqual(len(restored["candidates"]), 4)
        for house in restored["candidates"]:
            self.assertAlmostEqual(house["coordinates"][1], self.point(0, 0)[1])

    def test_a_clipped_roof_without_an_automatic_pin_remains_available_for_verification(self):
        clipped = {"id": "offset-gate", "geometry": mapping(box(*self.point(0, 0), *self.point(9, 16)))}
        neighbors = [{"id": str(index), "geometry": mapping(box(*self.point(west, 2), *self.point(west + 6, 10)))}
                     for index, west in enumerate((9, 15, 21))]
        self.feature["geometry"] = mapping(box(*self.point(7, 1), *self.point(28, 7)))
        road = self.road(-5, 35, -6)
        cropped = self.locate([clipped, *neighbors], [road])
        self.assertEqual(cropped["frontage"]["status"], "matched")
        self.assertEqual([house["id"] for house in cropped["candidates"]], ["0", "1", "2"])
        self.assertEqual(cropped["footprintCount"], 3)
        evidence = next(outline for outline in cropped["footprints"] if outline["id"] == clipped["id"])
        self.assertTrue(evidence["verificationOnly"])
        self.assertEqual(evidence["geometry"], clipped["geometry"])
        self.assertTrue(shape(evidence["geometry"]).covers(Point(self.point(8, 2))))

        self.feature["geometry"] = mapping(box(*self.point(-1, -1), *self.point(28, 17)))
        restored = self.locate([clipped, *neighbors], [road])
        self.assertEqual([house["id"] for house in restored["candidates"]], ["offset-gate", "0", "1", "2"])
        self.assertFalse(restored["footprints"][0].get("verificationOnly", False))

    def test_shallow_selection_keeps_doors_whose_roof_centers_are_outside(self):
        buildings = [
            {"id": str(index), "geometry": mapping(box(*self.point(7 * index, 2), *self.point(7 * (index + 1), 14)))}
            for index in range(4)
        ]
        buildings.append({"id": "door-outside", "geometry": mapping(box(*self.point(28, 0), *self.point(35, 16)))})
        self.feature = {"geometry": mapping(box(*self.point(-1, 1), *self.point(36, 7)))}
        roads = [self.road(-5, 42, -6)]
        result = self.locate(buildings, roads)
        self.assertEqual([house["id"] for house in result["candidates"]], ["0", "1", "2", "3"])
        self.assertEqual(result["footprints"][0]["geometry"], buildings[0]["geometry"])
        for index, house in enumerate(result["candidates"]):
            self.assertAlmostEqual(house["coordinates"][0], self.point(7 * index + 3.5, 2)[0])
            self.assertAlmostEqual(house["coordinates"][1], self.point(0, 2)[1])
            for actual, expected in zip(house["roofAnchor"], self.point(7 * index + 3.5, 8), strict=True):
                self.assertAlmostEqual(actual, expected)
            for actual, expected in zip(house["roofRoadPoint"], self.point(7 * index + 3.5, -6), strict=True):
                self.assertAlmostEqual(actual, expected)
            self.assertLess(result["footprints"][index]["anchor"][1], house["roofAnchor"][1])

        self.feature = {"geometry": mapping(box(*self.point(-1, 10), *self.point(36, 13)))}
        self.assertEqual(self.locate(buildings, roads)["candidates"], [])

    def test_shallow_selection_matches_the_road_over_the_occupied_span(self):
        for count, padding, pitch, width in ((7, 10, 68 / 7, 68 / 7), (10, 12, 6, 5)):
            starts = [padding + pitch * index for index in range(count)]
            buildings = [
                {"id": str(index), "geometry": mapping(box(*self.point(west, 4), *self.point(west + width, 16)))}
                for index, west in enumerate(starts)
            ]
            end = starts[-1] + width
            road = self.road(padding, end, -4)
            for depth in (18, 8, 6, 18):
                with self.subTest(count=count, padding=padding, depth=depth):
                    self.feature = {"geometry": mapping(box(*self.point(0, 1), *self.point(end + padding, depth)))}
                    result = self.locate(buildings, [road])
                    self.assertEqual(result["frontage"]["status"], "matched")
                    self.assertEqual(len(result["footprints"]), count)
                    self.assertEqual([house["id"] for house in result["candidates"]], [str(index) for index in range(count)])
                    for house in result["candidates"]:
                        self.assertAlmostEqual(house["coordinates"][1], self.point(0, 4)[1])

    def test_parallel_roads_on_both_sides_leave_frontage_unassigned(self):
        result = self.locate([self.building("one", 0, 6), self.building("two", 6, 12)],
                             [self.road(-5, 35, -6), self.road(-5, 35, 14, "Back Street")])
        self.assertEqual(result["frontage"]["status"], "ambiguous")
        self.assertEqual(len(result["candidates"]), 2)
        self.assertNotIn("roadPoint", result["candidates"][0])

    def test_partial_road_with_a_turn_does_not_collide_at_the_endpoint(self):
        buildings = [self.building(str(i), 6 * i, 6 * (i + 1)) for i in reversed(range(4))]
        road = self.road(-5, 14, -6)
        road["geometry"] = mapping(LineString([self.point(-5, -6), self.point(14, -6), self.point(14, -2)]))
        result = self.locate(buildings, [road])
        self.assertEqual(result["frontage"]["status"], "none")
        self.assertEqual(len(result["candidates"]), 4)
        self.assertTrue(all("roadPoint" not in house for house in result["candidates"]))

    def test_road_path_excludes_the_turn_past_a_full_length_row(self):
        road = self.road(-5, 33, -6)
        road["geometry"] = mapping(LineString([self.point(-5, -6), self.point(33, -6), self.point(33, 7)]))
        result = self.locate([self.building("one", 0, 6), self.building("two", 18, 24)], [road])
        self.assertEqual(result["frontage"]["status"], "matched")
        for _, latitude in result["frontage"]["path"]:
            self.assertAlmostEqual(latitude, self.point(0, -6)[1])

    def test_dense_road_vertices_still_cover_the_same_frontage(self):
        road = self.road(-5, 33, -6)
        middle = [self.point(i * .5, -6) for i in range(20, 27)]
        road["geometry"] = mapping(LineString([self.point(-5, -6), *middle, self.point(33, -6)]))
        result = self.locate([self.building("one", 0, 6), self.building("two", 18, 24)], [road])
        self.assertEqual(result["frontage"]["status"], "matched")

    def test_drawn_padding_can_extend_past_road_covering_every_house(self):
        self.feature["geometry"] = mapping(box(*self.point(-3, -1), *self.point(27, 9)))
        buildings = [self.building(str(i), 6 * i, 6 * (i + 1)) for i in range(4)]
        result = self.locate(buildings, [self.road(0, 24, -6)])
        self.assertEqual(result["frontage"]["status"], "matched")
        self.assertTrue(all("roadPoint" in house for house in result["candidates"]))


class ReadNumberTests(unittest.TestCase):
    def model_response(self, value, *, refusal=False):
        content = {'type': 'refusal', 'refusal': 'Unable to process image'} if refusal else {
            'type': 'output_text', 'text': value if isinstance(value, str) else json.dumps(value),
        }
        return io.BytesIO(json.dumps({'status': 'completed', 'output': [{'type': 'message', 'content': [content]}]}).encode())

    def read_fixture(self, *responses, photo_size=(800, 600), check_retry=False, photo=None):
        reader = recognize_house_numbers if check_retry else recognize_numbers
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'test-fixture'}), \
             patch('addresses.open_photo', return_value=photo if photo is not None else Image.new('RGB', photo_size)), \
             patch('addresses.recognize_house_numbers', reader), \
             patch('house_number_vision.find_local_number', return_value=None), \
             patch('house_number_vision.urlopen', side_effect=responses) as request:
            result = read_number({'image': 'test-image'})
        self.requests = [json.loads(call.args[0].data) for call in request.call_args_list]
        return result

    @staticmethod
    def clue(number, surface='plaque', association='target', box=None, role='address_mark', view=None):
        clue = {'number': number, 'surface': surface, 'association': association, 'role': role,
                'box': [430, 300, 510, 370] if box is None else box}
        if view is not None:
            clue['view'] = view
        return clue

    def scan(self, *clues, single_frontage=True):
        return self.model_response({'singleFrontage': single_frontage, 'candidates': list(clues)})

    def crops(self, *readings, association='target', single_frontage=True, surface=None):
        return self.model_response({'singleFrontage': single_frontage, 'readings': [
            {'index': index, 'number': number, 'isAddressMark': mark, 'association': association, 'surface': surface}
            for index, number, mark in readings
        ]})

    def test_reports_unexpected_model_output_as_an_api_error(self):
        status, result = self.read_fixture(self.model_response('[]'))
        self.assertEqual(status, 502)
        self.assertIn('error', result)

    def test_missing_and_refused_results_are_retryable_errors(self):
        for response in (self.model_response('{}'), self.model_response(None, refusal=True),
                         self.model_response('{"candidates":[],"candidates":[]}')):
            status, data = self.read_fixture(response)
            self.assertEqual(status, 502)
            self.assertIn('error', data)

    def test_ignores_invalid_clues_in_an_otherwise_valid_scan(self):
        status, result = self.read_fixture(self.scan(
            self.clue(34), self.clue('unreadable'), self.clue('60', box=[1001, 0, 1030, 15]),
            single_frontage=False,
        ))
        self.assertEqual(status, 200)
        self.assertEqual(result, {'number': None, 'candidates': []})

    def test_accepts_a_number_on_the_targets_bin_and_filters_numeric_vehicle_plates(self):
        status, result = self.read_fixture(self.scan(
            self.clue('258', 'vehicle_plate', box=[710, 680, 840, 740]),
            self.clue('62', 'plaque', 'neighbor', box=[910, 400, 970, 440]), self.clue('60', 'bin'),
        ), self.crops((0, '60', True)))
        self.assertEqual(status, 200)
        self.assertEqual(result['number'], '60')
        self.assertEqual([clue['number'] for clue in result['candidates']], ['60', '62'])
        self.assertTrue(result['candidates'][0]['image'].startswith('data:image/jpeg;base64,'))
        self.assertNotIn('60', self.requests[1]['input'][0]['content'][2]['text'])

    def test_recovers_an_unreadable_plate_from_its_crop_and_normalizes_the_suffix(self):
        status, result = self.read_fixture(self.scan(self.clue(None)), self.crops((0, '34a', True)))
        self.assertEqual(status, 200)
        self.assertEqual(result['number'], '34A')
        self.assertTrue(result['candidates'][0]['readFromCrop'])

    def test_prefers_a_fixed_plate_to_a_different_bin_on_the_same_frontage(self):
        status, result = self.read_fixture(self.scan(
            self.clue('60', 'bin'), self.clue('58', 'pillar'),
        ), self.crops((0, '58', True), (1, '60', True)))
        self.assertEqual(status, 200)
        self.assertEqual(result['number'], '58')
        self.assertEqual([clue['number'] for clue in result['candidates']], ['58', '60'])

    def test_construction_year_and_postcode_do_not_conflict_with_the_house_number(self):
        status, result = self.read_fixture(self.scan(
            self.clue('1971', 'wall', role='other_text'), self.clue('52'),
            self.clue('70200', 'wall', role='other_text'),
        ), self.crops((0, '52', True)))
        self.assertEqual(status, 200)
        self.assertEqual(result['number'], '52')
        self.assertEqual([clue['number'] for clue in result['candidates']], ['52', '1971', '70200'])

    def test_crop_can_rule_out_unrelated_text_without_erasing_an_unresolved_number(self):
        clues = (self.clue('19', 'wall'), self.clue('53', 'door'))
        status, result = self.read_fixture(self.scan(*clues), self.crops((0, '19', True), (1, None, False)))
        self.assertEqual(status, 200)
        self.assertEqual(result['number'], '19')
        self.assertTrue(result['candidates'][1]['cropRejected'])
        status, result = self.read_fixture(self.scan(*clues), self.crops((0, '19', True), (1, None, None)))
        self.assertEqual(status, 200)
        self.assertIsNone(result['number'])

    def test_observed_pixel_coordinates_use_the_submitted_scene_size(self):
        status, result = self.read_fixture(
            self.scan(self.clue('19', box=[1422, 454, 1446, 475])),
            self.crops((0, '19', True)),
            photo_size=(2400, 704),
        )
        self.assertEqual(status, 200)
        self.assertEqual(result['number'], '19')
        self.assertEqual(result['candidates'][0]['box'], [694, 755, 706, 790])

    def test_detail_view_coordinates_point_to_the_original_mailbox(self):
        status, result = self.read_fixture(
            self.scan(self.clue(None, 'door')),
            self.scan(self.clue('8', 'bin', view='lower_left')),
            self.crops((0, '8', True), surface='mailbox'),
        )
        self.assertEqual(status, 200)
        self.assertEqual(result['number'], '8')
        self.assertEqual(result['candidates'][0]['box'], [267, 580, 316, 622])
        self.assertEqual(result['candidates'][0]['surface'], 'mailbox')

    def test_detail_scan_keeps_readable_evidence_when_ownership_is_uncertain(self):
        status, result = self.read_fixture(
            self.scan(self.clue(None, 'door')),
            self.scan(self.clue('8', 'mailbox', view='lower_left'), single_frontage=False),
            self.crops((0, '8', True), surface='mailbox'),
        )
        self.assertEqual(status, 200)
        self.assertIsNone(result['number'])
        self.assertEqual(result['candidates'][0]['number'], '8')
        self.assertEqual(result['candidates'][0]['association'], 'uncertain')
        self.assertTrue(result['candidates'][0]['readFromCrop'])

    def test_failed_detail_search_keeps_the_full_scene_candidate(self):
        status, result = self.read_fixture(
            self.scan(self.clue(None, 'door')),
            URLError('timeout'),
            self.crops((0, '58', True), surface='door'),
        )
        self.assertEqual(status, 200)
        self.assertEqual(result['number'], '58')

    def test_shared_frontage_does_not_trigger_the_detail_scan(self):
        status, result = self.read_fixture(self.scan(single_frontage=False))
        self.assertEqual(status, 200)
        self.assertEqual(result, {'number': None, 'candidates': []})
        self.assertEqual(len(self.requests), 1)

    def test_crop_removes_a_vehicle_plate_initially_mistaken_for_a_wall_number(self):
        status, result = self.read_fixture(
            self.scan(self.clue('258', 'wall')), self.crops((0, None, False), surface='vehicle_plate'),
        )
        self.assertEqual(status, 200)
        self.assertEqual(result, {'number': None, 'candidates': []})

    def test_crop_recovers_a_suffix_missed_in_the_scene_scan(self):
        status, result = self.read_fixture(self.scan(self.clue('312', 'pillar')), self.crops((0, '312 b', True)))
        self.assertEqual(status, 200)
        self.assertEqual(result['number'], '312B')
        self.assertTrue(result['candidates'][0]['readFromCrop'])

    def test_exact_suffix_on_a_second_target_object_completes_the_same_base(self):
        clues = (self.clue('312', 'pillar'), self.clue('312B', 'mailbox'))
        status, result = self.read_fixture(self.scan(*clues), self.crops((0, '312', True), (1, '312B', True)))
        self.assertEqual(status, 200)
        self.assertEqual(result['number'], '312B')

    def test_crop_recheck_can_keep_a_readable_number_unassigned(self):
        status, result = self.read_fixture(
            self.scan(self.clue('19')), self.crops((0, '19', True), association='uncertain'),
        )
        self.assertEqual(status, 200)
        self.assertIsNone(result['number'])
        self.assertEqual(result['candidates'][0]['association'], 'uncertain')
        self.assertTrue(result['candidates'][0]['readFromCrop'])

    def test_a_photo_with_multiple_entrances_has_evidence_without_a_suggestion(self):
        for scan_single, crop_single in ((False, True), (True, False)):
            status, result = self.read_fixture(
                self.scan(self.clue('19'), single_frontage=scan_single),
                self.crops((0, '19', True), single_frontage=crop_single),
            )
            self.assertEqual(status, 200)
            self.assertIsNone(result['number'])
            self.assertEqual(result['candidates'][0]['number'], '19')
            self.assertEqual(result['candidates'][0]['association'], 'uncertain')

    def test_retains_conflicts_without_suggesting_the_neighbor_or_bin(self):
        status, result = self.read_fixture(self.scan(
            self.clue('58'), self.clue('60', 'bin'), self.clue('62', 'pillar', 'neighbor'),
        ), self.crops((0, '56', True), (1, '60', True)))
        self.assertEqual(status, 200)
        self.assertIsNone(result['number'])
        self.assertEqual(result['candidates'][0]['alternate'], '56')

    def test_leaves_a_shared_bin_unassigned_and_skips_the_second_call(self):
        status, result = self.read_fixture(self.scan(self.clue('60', 'bin', 'uncertain')))
        self.assertEqual(status, 200)
        self.assertIsNone(result['number'])
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.read_fixture(self.scan(self.clue('123', 'vehicle_plate'), single_frontage=False)),
                         (200, {'number': None, 'candidates': []}))

    def test_preserves_the_evidence_when_the_crop_request_fails(self):
        status, result = self.read_fixture(self.scan(self.clue('58')), URLError('timeout'))
        self.assertEqual(status, 200)
        self.assertIsNone(result['number'])
        self.assertEqual(result['candidates'][0]['number'], '58')
        self.assertFalse(result['candidates'][0]['readFromCrop'])

    def test_missing_number_uses_additional_vision_with_original_detail(self):
        status, result = self.read_fixture(
            self.scan(single_frontage=False),
            self.scan(self.clue('8', 'mailbox')),
            self.crops((0, '8', True), surface='mailbox'),
            check_retry=True,
        )
        self.assertEqual(status, 200)
        self.assertEqual(result['number'], '8')
        self.assertEqual([request['model'] for request in self.requests],
                         ['gpt-5.4-mini', 'gpt-6.2-sol', 'gpt-6.2-sol'])
        for request in self.requests[1:]:
            self.assertEqual(request['reasoning'], {'effort': 'low'})
            photos = [item for item in request['input'][0]['content'] if item['type'] == 'input_image']
            self.assertTrue(photos)
            self.assertTrue(all(photo['detail'] == 'original' for photo in photos))

    def test_additional_vision_keeps_unassigned_readable_evidence(self):
        status, result = self.read_fixture(
            self.scan(single_frontage=False),
            self.scan(self.clue('8', 'mailbox'), single_frontage=False),
            self.crops((0, '8', True)), check_retry=True,
        )
        self.assertEqual(status, 200)
        self.assertIsNone(result['number'])
        self.assertEqual(result['candidates'][0]['number'], '8')
        self.assertEqual(result['candidates'][0]['association'], 'uncertain')
        self.assertTrue(result['candidates'][0]['readFromCrop'])

    def test_additional_vision_cannot_assign_a_number_previously_read_on_a_neighbor(self):
        plate = self.clue(None, 'vehicle_plate', 'uncertain', [620, 322, 682, 366], role='other_text')
        for exclusions in ((), (plate,)):
            with self.subTest(plate_found=bool(exclusions)):
                status, result = self.read_fixture(
                    self.scan(self.clue('80', association='neighbor'), single_frontage=False),
                    self.scan(self.clue('80'), *exclusions), self.crops((0, '80', True)),
                    check_retry=True,
                )
                self.assertEqual(status, 200)
                self.assertIsNone(result['number'])
                self.assertEqual(result['candidates'][0]['association'], 'neighbor')

    def test_a_blocked_retry_number_does_not_hide_other_verified_crops(self):
        status, result = self.read_fixture(
            self.scan(self.clue('80', association='neighbor', box=[710, 280, 800, 360]), single_frontage=False),
            self.scan(self.clue('80'), self.clue('90', 'bin', box=[560, 525, 680, 650])),
            self.crops((0, '80', True), (1, '90', True)), check_retry=True,
        )
        self.assertEqual(status, 200)
        self.assertIsNone(result['number'])
        self.assertEqual([(clue['number'], clue['association'], clue['readFromCrop']) for clue in result['candidates']],
                         [('90', 'target', True), ('80', 'neighbor', False)])

    def test_final_closeup_cannot_reassign_a_number_from_outside_the_target(self):
        for first in (self.clue('80', association='neighbor'), self.clue('80', role='other_text')):
            with self.subTest(association=first['association'], role=first['role']):
                status, result = self.read_fixture(
                    self.scan(first, single_frontage=False),
                    self.scan(self.clue('88', box=[466, 520, 502, 550])), self.crops((0, '88', True)),
                    self.model_response({'cells': ['DL', 'EL', 'DM', 'EM']}),
                    self.inscription('80', legibility='clear'), self.inscription('80'),
                    check_retry=True,
                )
                self.assertEqual(status, 200)
                self.assertIsNone(result['number'])
                clue, = result['candidates']
                self.assertEqual((clue['number'], clue['role']), ('80', first['role']))
                self.assertEqual({request['text']['format']['name'] for request in self.requests[-2:]},
                                 {'localized_inscription_1', 'localized_inscription_2'})

    def test_detail_scan_retains_full_scene_outside_target_evidence(self):
        status, result = self.read_fixture(
            self.scan(self.clue('80', association='uncertain', role='other_text')),
            self.scan(self.clue('88', box=[466, 520, 502, 550], view='lower_left')),
            self.crops((0, '88', True)),
            self.model_response({'cells': ['DL', 'EL', 'DM', 'EM']}),
            self.inscription('80', legibility='clear'), self.inscription('80'),
            check_retry=True,
        )
        self.assertEqual(status, 200)
        self.assertIsNone(result['number'])
        self.assertIn(('80', 'other_text'), [(clue['number'], clue['role']) for clue in result['candidates']])
        self.assertEqual({request['text']['format']['name'] for request in self.requests[-2:]},
                         {'localized_inscription_1', 'localized_inscription_2'})

    def test_closeup_does_not_read_a_known_plate_next_to_the_target_mark(self):
        mark_box = [466, 520, 502, 550]
        plate = self.clue(None, 'vehicle_plate', 'uncertain', [509, 525, 534, 542], role='other_text')
        status, result = self.read_fixture(
            self.scan(self.clue('47', box=mark_box), plate),
            self.crops((0, '47', True)), self.model_response({'cells': ['DL', 'EL', 'DM', 'EM']}),
            self.inscription('91', legibility='clear'), self.inscription('91'), check_retry=True,
        )
        self.assertEqual(status, 200)
        self.assertIsNone(result['number'])
        clue, = result['candidates']
        self.assertEqual((clue['number'], clue['box'], clue['readFromCrop']), ('47', mark_box, False))
        self.assertEqual(self.requests[-1]['text']['format']['name'], 'house_mark_cells')

    def test_contextual_reread_cannot_see_a_known_plate_in_the_padded_crop(self):
        photo = Image.new('RGB', (800, 600), 'white')
        plate_box = [510, 395, 545, 420]
        target_box = [400, 390, 500, 430]
        ImageDraw.Draw(photo).rectangle((410, 238, 434, 250), fill='red')
        ImageDraw.Draw(photo).rectangle((323, 237, 395, 255), fill='green')
        mark = self.clue(None, box=target_box)
        plate = self.clue(None, 'vehicle_plate', 'uncertain', plate_box, role='other_text')
        for retry in (False, True):
            with self.subTest(retry=retry):
                scans = (self.scan(plate, single_frontage=False), self.scan(mark)) if retry else (self.scan(mark, plate),)
                status, result = self.read_fixture(*scans, self.crops((0, None, None)), photo=photo, check_retry=retry)
                self.assertEqual(status, 200)
                self.assertIsNone(result['number'])
                view, = [r for r in self.requests if r['text']['format']['name'] == 'house_number_crops']
                images = [item for item in view['input'][0]['content'] if item['type'] == 'input_image']
                for bounds, item in zip(((0, 0, *photo.size), evidence_region(photo, target_box)), images, strict=True):
                    with Image.open(io.BytesIO(base64.b64decode(item['image_url'].split(',', 1)[1]))) as image:
                        left, top, right, bottom = bounds

                        def pixel(x, y):
                            return image.getpixel((int((x - left) * image.width / (right - left)),
                                                   int((y - top) * image.height / (bottom - top))))

                        self.assertLess(max(pixel(422, 244)), 60)
                        self.assertGreater(pixel(362, 244)[1], 100)

    def test_a_plate_discovered_in_a_crop_invalidates_other_readings_exposed_to_it(self):
        mark = self.clue(None, box=[220, 300, 340, 390])
        plate_as_pillar = self.clue('91', 'pillar', box=[350, 310, 405, 367])
        status, result = self.read_fixture(
            self.scan(plate_as_pillar, mark),
            self.model_response({'singleFrontage': True, 'readings': [
                {'index': 0, 'number': None, 'isAddressMark': False, 'association': 'target', 'surface': 'vehicle_plate'},
                {'index': 1, 'number': '91', 'isAddressMark': True, 'association': 'target', 'surface': 'plaque'},
            ]}),
        )
        self.assertEqual(status, 200)
        self.assertIsNone(result['number'])
        clue, = result['candidates']
        self.assertEqual(clue['box'], mark['box'])
        self.assertIsNone(clue['number'])
        self.assertFalse(clue['readFromCrop'])

    def test_retry_does_not_keep_primary_crops_exposed_to_a_later_plate(self):
        mark = self.clue('58', box=[710, 300, 810, 390])
        wrong = self.clue('91', 'pillar', box=[220, 300, 340, 390])
        plate = self.clue(None, 'vehicle_plate', 'uncertain', [350, 310, 405, 367], role='other_text')
        status, result = self.read_fixture(
            self.scan(mark, wrong), self.crops((0, '58', True), (1, '91', True)),
            self.scan(mark, plate), self.crops((0, '58', True)), check_retry=True,
        )
        self.assertEqual(status, 200)
        self.assertEqual(result['number'], '58')
        self.assertEqual([clue['number'] for clue in result['candidates']], ['58'])

    def test_retry_invalidates_neighbor_classification_from_a_contaminated_crop(self):
        mark = self.clue('58', box=[710, 300, 810, 390])
        nearby = self.clue('58', 'pillar', box=[220, 300, 340, 390])
        plate = self.clue(None, 'vehicle_plate', 'uncertain', [350, 310, 405, 367], role='other_text')
        status, result = self.read_fixture(
            self.scan(mark, nearby),
            self.model_response({'singleFrontage': True, 'readings': [
                {'index': 0, 'number': '58', 'isAddressMark': True, 'association': 'target', 'surface': 'plaque'},
                {'index': 1, 'number': None, 'isAddressMark': None, 'association': 'neighbor', 'surface': 'pillar'},
            ]}),
            self.scan(mark, plate), self.crops((0, '58', True)), check_retry=True,
        )
        self.assertEqual(status, 200)
        self.assertEqual(result['number'], '58')
        self.assertEqual([clue['association'] for clue in result['candidates']], ['target'])

    def test_a_primary_crop_cannot_suggest_number_seen_in_unrelated_text(self):
        status, result = self.read_fixture(
            self.scan(self.clue(None, box=[380, 300, 560, 420]),
                      self.clue('80', association='uncertain', role='other_text')),
            self.crops((0, '80', True)),
        )
        self.assertEqual(status, 200)
        self.assertIsNone(result['number'])
        self.assertIn(('80', 'other_text'), [(clue['number'], clue['role']) for clue in result['candidates']])

    def test_response_caps_merged_evidence_after_evaluating_the_full_scene(self):
        scene = self.clue('80', association='uncertain', role='other_text')
        details = [self.clue(str(101 + index), association='uncertain', role='other_text', view='lower_right')
                   for index in range(9)]
        for number, expected in (('80', None), ('88', '88')):
            with self.subTest(number=number):
                status, result = self.read_fixture(
                    self.scan(scene),
                    self.scan(self.clue(number, box=[380, 300, 560, 420], view='lower_left'), *details),
                    self.crops((0, number, True)),
                )
                self.assertEqual(status, 200)
                self.assertEqual(result['number'], expected)
                self.assertEqual(len(result['candidates']), 10)
                self.assertEqual(result['candidates'][0]['number'], number)
                if expected is None:
                    self.assertIn(('80', 'other_text'), [(clue['number'], clue['role']) for clue in result['candidates']])

    def test_a_neighbor_crop_alternate_blocks_the_target_suggestion(self):
        status, result = self.read_fixture(
            self.scan(self.clue('52'), self.clue('88')),
            self.model_response({'singleFrontage': True, 'readings': [
                {'index': 0, 'number': '52', 'isAddressMark': True, 'association': 'target', 'surface': 'plaque'},
                {'index': 1, 'number': '52', 'isAddressMark': True, 'association': 'neighbor', 'surface': 'plaque'},
            ]}),
        )
        self.assertEqual(status, 200)
        self.assertIsNone(result['number'])
        self.assertIn(('neighbor', '88', '52'), [
            (clue['association'], clue['number'], clue['alternate']) for clue in result['candidates']
        ])

    def test_retry_keeps_conflicting_target_readings_until_the_same_mark_is_ruled_out(self):
        plaque = self.clue('58', box=[220, 300, 340, 390])
        pillar = self.clue('56', 'pillar', box=[480, 305, 600, 395])
        shifted_pillar = self.clue('56', 'pillar', box=[481, 307, 601, 396])
        for rejects_pillar in (False, True):
            with self.subTest(rejects_pillar=rejects_pillar):
                retry_scan = self.scan(plaque, shifted_pillar) if rejects_pillar else self.scan(plaque)
                retry_crop = self.crops((0, '58', True), (1, None, False)) if rejects_pillar else self.crops((0, '58', True))
                status, result = self.read_fixture(
                    self.scan(plaque, pillar), self.crops((0, '58', True), (1, '56', True)),
                    retry_scan, retry_crop, check_retry=True,
                )
                self.assertEqual(status, 200)
                self.assertEqual(result['number'], '58' if rejects_pillar else None)
                self.assertEqual([clue['number'] for clue in result['candidates']], ['58', '56'])
                self.assertEqual(result['candidates'][1]['cropRejected'], rejects_pillar)

    def test_an_inconclusive_retry_cannot_downgrade_an_earlier_confirmed_mark(self):
        plaque = self.clue('58', box=[220, 300, 340, 390])
        pillar = self.clue('56', 'pillar', box=[480, 305, 600, 395])
        status, result = self.read_fixture(
            self.scan(plaque, pillar), self.crops((0, '58', True), (1, '56', True)),
            self.scan(plaque, self.clue('56', 'other', box=pillar['box'])),
            self.crops((0, '58', True), (1, None, None)), check_retry=True,
        )
        self.assertEqual(status, 200)
        self.assertIsNone(result['number'])
        self.assertEqual([(clue['number'], clue['surface'], clue['readFromCrop']) for clue in result['candidates']],
                         [('58', 'plaque', True), ('56', 'pillar', True)])

    def test_retry_preserves_disagreements_from_either_attempt(self):
        plaque = self.clue('58', box=[220, 300, 340, 390])
        pillar = self.clue('55', 'pillar', box=[480, 305, 600, 395])
        for primary_has_conflict in (True, False):
            with self.subTest(primary_has_conflict=primary_has_conflict):
                responses = (
                    self.scan(plaque, pillar), self.crops((0, '56', True), (1, '55', True)),
                    self.scan(pillar), self.crops((0, '55', True)),
                ) if primary_has_conflict else (
                    self.scan(single_frontage=False), self.scan(plaque), self.crops((0, '56', True)),
                )
                status, result = self.read_fixture(*responses, check_retry=True)
                self.assertEqual(status, 200)
                self.assertIsNone(result['number'])
                conflicts = [(clue['number'], clue['alternate']) for clue in result['candidates'] if clue['alternate']]
                self.assertEqual(conflicts, [('58', '56')])

    def test_retry_removes_a_mark_identified_as_a_vehicle_plate(self):
        plaque = self.clue('58', box=[220, 300, 340, 390])
        pillar = self.clue('56', 'pillar', box=[680, 305, 800, 395])
        configurations = {
            'scene': ('vehicle_plate', [682, 306, 801, 396]),
            'scene_full_plate': ('vehicle_plate', [664, 274, 823, 427]),
            'scene_plate_edge': ('vehicle_plate', [681, 285, 821, 420]),
            'crop': ('pillar', [682, 306, 801, 396]),
            'crop_without_other_read': ('pillar', [682, 306, 801, 396]),
        }
        for method, (surface, mark_box) in configurations.items():
            with self.subTest(method=method):
                readings = [{'index': 0, 'number': '58', 'isAddressMark': True,
                             'association': 'target', 'surface': 'plaque'}]
                if surface == 'pillar':
                    readings.append({'index': 1, 'number': None, 'isAddressMark': False,
                                     'association': 'target', 'surface': 'vehicle_plate'})
                if method == 'crop_without_other_read':
                    readings.pop(0)
                status, result = self.read_fixture(
                    self.scan(plaque, pillar), self.crops((0, '58', True), (1, '56', True)),
                    self.scan(plaque, self.clue('56', surface, box=mark_box)),
                    self.model_response({'singleFrontage': True, 'readings': readings}), check_retry=True,
                )
                self.assertEqual(status, 200)
                self.assertEqual(set(result), {'number', 'candidates'})
                self.assertEqual(result['number'], None if method == 'crop_without_other_read' else '58')
                self.assertEqual([clue['number'] for clue in result['candidates']], ['58'])

    def test_a_suggestion_skips_the_additional_model(self):
        status, result = self.read_fixture(
            self.scan(self.clue('80')), self.crops((0, '80', True)), check_retry=True,
        )
        self.assertEqual(status, 200)
        self.assertEqual(result['number'], '80')
        self.assertEqual(len(self.requests), 2)

    def test_additional_vision_failure_keeps_existing_evidence(self):
        status, result = self.read_fixture(
            self.scan(self.clue('8', 'mailbox', 'uncertain'), single_frontage=False),
            URLError('timeout'), check_retry=True,
        )
        self.assertEqual(status, 200)
        self.assertIsNone(result['number'])
        self.assertEqual(result['candidates'][0]['number'], '8')

    def outlined_photo(self, color=(28, 220, 82)):
        photo = Image.new('RGB', (800, 600), (103, 102, 97))
        ImageDraw.Draw(photo).rectangle((110, 252, 195, 307), outline=color, width=4)
        return photo

    def jpeg_photo(self, photo, quality):
        blob = io.BytesIO()
        photo.save(blob, 'JPEG', quality=quality, subsampling=2)
        return open_photo(base64.b64encode(blob.getvalue()))

    def marked_number(self, number, *, legibility='clear', single_frontage=True, is_address_mark=True):
        return self.model_response({
            'singleFrontage': single_frontage, 'isAddressMark': is_address_mark,
            'association': 'target', 'surface': 'pillar', 'number': number,
            'legibility': legibility, 'strokes': 'The indented mark is visible.',
        })

    def inscription(self, number, *, legibility='uncertain'):
        return self.model_response({'number': number, 'legibility': legibility, 'strokes': 'Observed strokes.'})

    def test_outlined_plate_is_read_from_its_interior_at_full_detail(self):
        photo = self.outlined_photo()
        status, result = self.read_fixture(self.marked_number('47'), self.inscription('47'),
                                           check_retry=True, photo=photo)
        self.assertEqual(status, 200)
        self.assertEqual(result['number'], '47')
        self.assertEqual(result['candidates'][0]['box'], [142, 427, 240, 507])
        self.assertTrue(result['candidates'][0]['readFromCrop'])
        full, optical = [request['input'][0]['content'] for request in self.requests]
        self.assertEqual(len(full), 4)
        self.assertEqual(len(optical), 4)
        for content in (full, optical):
            self.assertNotIn('47', content[0]['text'])
            self.assertTrue(all(image['detail'] == 'original' for image in content[1:]))
        self.assertEqual(full[2], optical[1])
        with Image.open(io.BytesIO(base64.b64decode(full[2]['image_url'].split(',', 1)[1]))) as crop:
            self.assertEqual(max(crop.size), 650)
            self.assertEqual(crop.getcolors(), [(crop.width * crop.height, (103, 102, 97))])

    def test_jpeg_annotation_uses_the_same_marked_region_reader(self):
        photo = self.outlined_photo((244, 20, 34))
        ImageDraw.Draw(photo).text((124, 263), '47', fill='white')
        for quality in (75, 95, 100):
            with self.subTest(quality=quality):
                status, result = self.read_fixture(
                    self.marked_number('47'), self.inscription('47'), check_retry=True,
                    photo=self.jpeg_photo(photo, quality),
                )
                self.assertEqual(status, 200)
                self.assertEqual(result['number'], '47')
                self.assertEqual(result['candidates'][0]['box'], [142, 427, 240, 507])
                self.assertTrue(result['candidates'][0]['readFromCrop'])
                self.assertEqual(self.requests[0]['text']['format']['name'], 'outlined_address_mark')
                self.assertEqual(len(self.requests), 2)

    def test_large_jpeg_keeps_a_thin_annotation(self):
        for size, box in (
            ((2400, 1800), (330, 756, 585, 921)),
            ((4000, 3000), (550, 1260, 975, 1536)),
            ((6000, 4000), (949, 1501, 1337, 1783)),
        ):
            with self.subTest(size=size):
                photo = Image.new('RGB', size, (103, 102, 97))
                ImageDraw.Draw(photo).rectangle(box, outline=(244, 20, 34), width=4)
                region = outlined_region(self.jpeg_photo(photo, 75))
                self.assertIsNotNone(region)
                left, top, right, bottom = box
                for actual, expected in zip(region, (left + 4, top + 4, right - 3, bottom - 3), strict=True):
                    self.assertAlmostEqual(actual, expected, delta=3)

    def test_jpeg_bleed_does_not_hide_a_continuous_annotation_side(self):
        photo = Image.new('RGB', (4000, 3000), (135, 119, 107))
        ImageDraw.Draw(photo).rectangle((556, 1261, 817, 1401), outline=(240, 180, 5), width=4)
        region = outlined_region(self.jpeg_photo(photo, 75))
        self.assertIsNotNone(region)
        for actual, expected in zip(region, (560, 1265, 814, 1398), strict=True):
            self.assertAlmostEqual(actual, expected, delta=3)

    def test_outlined_plate_with_conflicting_readings_keeps_both_as_evidence(self):
        status, result = self.read_fixture(self.marked_number('47'), self.inscription('41'),
                                           check_retry=True, photo=self.outlined_photo())
        self.assertEqual(status, 200)
        self.assertIsNone(result['number'])
        clue, = result['candidates']
        self.assertEqual((clue['number'], clue['alternate']), ('47', '41'))
        self.assertFalse(clue['readFromCrop'])

    def test_outlined_number_does_not_assign_ambiguous_or_unreadable_marks(self):
        for responses in ((self.marked_number('47', single_frontage=False),),
                          (self.marked_number('47', legibility='uncertain'), self.inscription('47'))):
            status, result = self.read_fixture(*responses, check_retry=True, photo=self.outlined_photo())
            self.assertEqual(status, 200)
            self.assertIsNone(result['number'])
            self.assertFalse(result['candidates'][0]['readFromCrop'])

    def test_multiple_or_solid_color_regions_do_not_override_the_scene_scan(self):
        photo = self.outlined_photo()
        draw = ImageDraw.Draw(photo)
        draw.rectangle((310, 152, 395, 207), outline=(250, 48, 139), width=4)
        self.assertIsNone(outlined_region(photo))
        photo = Image.new('RGB', (800, 600))
        ImageDraw.Draw(photo).rectangle((110, 252, 195, 307), fill=(28, 220, 82))
        self.assertIsNone(outlined_region(photo))

    def test_jpeg_still_rejects_two_outlines_or_a_filled_region(self):
        color = (244, 20, 34)
        photo = self.outlined_photo(color)
        ImageDraw.Draw(photo).rectangle((310, 152, 395, 207), outline=color, width=4)
        self.assertIsNone(outlined_region(self.jpeg_photo(photo, 85)))
        photo = Image.new('RGB', (800, 600), (103, 102, 97))
        ImageDraw.Draw(photo).rectangle((110, 252, 195, 307), fill=color)
        self.assertIsNone(outlined_region(self.jpeg_photo(photo, 85)))

    def test_a_non_address_annotation_does_not_replace_the_scene_scan(self):
        status, result = self.read_fixture(
            self.marked_number(None, is_address_mark=False), self.scan(self.clue('47')),
            self.crops((0, '47', True)), check_retry=True, photo=self.outlined_photo(),
        )
        self.assertEqual(status, 200)
        self.assertEqual(result['number'], '47')
        self.assertEqual(len(self.requests), 3)

    def test_unmarked_small_mark_uses_a_local_crop_and_two_blind_reads(self):
        box = [466, 520, 502, 550]
        status, result = self.read_fixture(
            self.scan(self.clue('47', 'pillar', box=box)), self.crops((0, '41', True)),
            self.model_response({'cells': ['DL', 'EL', 'DM', 'EM']}),
            self.inscription('47', legibility='clear'), self.inscription('47'), check_retry=True,
        )
        self.assertEqual(status, 200)
        self.assertEqual(result['number'], '47')
        clue, = result['candidates']
        self.assertTrue(clue['readFromCrop'])
        self.assertIsNone(clue['alternate'])
        left, top, right, bottom = clue['box']
        self.assertLess(left, box[0])
        self.assertGreater(right, box[2])
        self.assertLess(top, box[1])
        self.assertGreater(bottom, box[3])
        self.assertLess(right - left, 200)
        independent_requests = sorted(self.requests[3:], key=lambda request: request['text']['format']['name'])
        for request, modes in zip(independent_requests, (['RGB', 'L'], ['L', 'L']), strict=True):
            prompt, *views = request['input'][0]['content']
            self.assertNotIn('47', prompt['text'])
            self.assertNotIn('41', prompt['text'])
            received_modes = []
            for view in views:
                self.assertEqual(view['detail'], 'original')
                image = base64.b64decode(view['image_url'].split(',', 1)[1])
                with Image.open(io.BytesIO(image)) as crop:
                    received_modes.append(crop.mode)
                    self.assertEqual(max(crop.size), 650)
            self.assertEqual(received_modes, modes)

    def test_unmarked_small_number_stays_pending_if_the_closeups_disagree(self):
        status, result = self.read_fixture(
            self.scan(self.clue('47', 'plaque', box=[466, 520, 502, 550])), self.crops((0, '47', True)),
            self.model_response({'cells': ['DL', 'EL', 'DM', 'EM']}),
            self.inscription('47', legibility='clear'), self.inscription('41'), check_retry=True,
        )
        self.assertEqual(status, 200)
        self.assertIsNone(result['number'])
        clue, = result['candidates']
        self.assertEqual({clue['number'], clue['alternate']}, {'47', '41'})
        self.assertFalse(clue['readFromCrop'])

    def test_localizing_to_an_unrelated_part_of_the_photo_does_not_confirm_a_mark(self):
        status, result = self.read_fixture(
            self.scan(self.clue('47', box=[466, 520, 502, 550])), self.crops((0, '47', True)),
            self.model_response({'cells': ['AK']}), check_retry=True,
        )
        self.assertEqual(status, 200)
        self.assertIsNone(result['number'])
        self.assertFalse(result['candidates'][0]['readFromCrop'])
        self.assertEqual(len(self.requests), 3)

    def test_a_small_location_correction_can_recover_digits_above_the_scene_box(self):
        box = [466, 520, 502, 590]
        status, result = self.read_fixture(
            self.scan(self.clue('47', box=box)), self.crops((0, None, None)),
            self.model_response({'cells': ['DL']}),
            self.inscription('47', legibility='clear'), self.inscription('47'), check_retry=True,
        )
        self.assertEqual(status, 200)
        self.assertEqual(result['number'], '47')
        self.assertLess(result['candidates'][0]['box'][3], box[1])

    def test_the_independent_views_overlap_and_return_in_their_original_order(self):
        started = Barrier(2, timeout=2)

        def read_view(_key, _model, name, *_args, **_kwargs):
            started.wait()
            if name == 'localized_inscription_1':
                raise VisionError('temporary failure')
            return {'number': '47', 'legibility': 'clear'}

        with patch('house_number_vision.ask_vision', side_effect=read_view) as model:
            results = read_inscription_views([{'type': 'input_image'}] * 3, 'test-fixture', monotonic() + 10)
        self.assertEqual(results, [{}, {'number': '47', 'legibility': 'clear'}])
        self.assertEqual(model.call_count, 2)


class LocalOCRTests(unittest.TestCase):
    @staticmethod
    def text_result(texts, scores=None, boxes=None):
        return SimpleNamespace(txts=texts, scores=scores or [0.99] * len(texts), boxes=boxes)

    @staticmethod
    def quad(x, y):
        return ((x, y), (x + 50, y), (x + 50, y + 23), (x, y + 23))

    def test_local_candidate_works_without_a_key_and_keeps_ownership_unverified(self):
        photo = Image.new('RGB', (640, 480), (128, 70, 20))
        ImageDraw.Draw(photo).text((221, 194), '47B', fill='white')
        responses = [self.text_result(['No. 47 b'], boxes=[self.quad(210, 190)]), self.text_result(['47B'])]
        with patch.dict(os.environ, {'OPENAI_API_KEY': ''}), \
             patch('addresses.open_photo', return_value=photo), \
             patch('local_house_ocr._read_text', side_effect=responses) as ocr, \
             patch('house_number_vision.ask_vision') as vision:
            status, result = read_number({'image': 'test-image'})
        self.assertEqual(status, 200)
        self.assertIsNone(result['number'])
        clue, = result['candidates']
        self.assertEqual((clue['number'], clue['source'], clue['association']), ('47B', 'local_ocr', 'uncertain'))
        self.assertEqual(clue['role'], 'other_text')
        self.assertTrue(clue['readFromCrop'])
        self.assertEqual([call.kwargs['detect'] for call in ocr.call_args_list], [True, False])
        gray = ocr.call_args_list[1].args[0]
        self.assertEqual(gray.tobytes(), gray.convert('L').convert('RGB').tobytes())
        vision.assert_not_called()

    def test_a_configured_vision_reader_checks_the_scene_even_if_local_ocr_could_read_a_plate(self):
        photo = Image.new('RGB', (640, 480))
        responses = [self.text_result(['258'], boxes=[self.quad(210, 190)]), self.text_result(['258'])]
        scan = {'singleFrontage': False, 'candidates': [
            {'number': '258', 'surface': 'vehicle_plate', 'association': 'uncertain',
             'role': 'other_text', 'box': [325, 384, 411, 450]},
        ]}
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'test-fixture'}), \
             patch('addresses.open_photo', return_value=photo), \
             patch('local_house_ocr._read_text', side_effect=responses) as ocr, \
             patch('house_number_vision.ask_vision', return_value=scan) as vision:
            status, result = read_number({'image': 'test-image'})
        self.assertEqual((status, result), (200, {'number': None, 'candidates': []}))
        self.assertGreaterEqual(vision.call_count, 1)
        ocr.assert_not_called()

    def test_ambiguous_or_missing_local_numbers_call_the_existing_vision_pipeline(self):
        photo = Image.new('RGB', (640, 480))
        cases = (
            [None],
            [self.text_result(['47', '51'], boxes=[self.quad(210, 190), self.quad(330, 210)])],
            [self.text_result(['WQR', '5978'], boxes=[self.quad(210, 161), self.quad(210, 190)])],
            [self.text_result(['47'], scores=[0.6], boxes=[self.quad(210, 190)])],
            [self.text_result(['47'], boxes=[self.quad(210, 190)]), self.text_result(['41'])],
        )
        for responses in cases:
            with self.subTest(responses=responses), patch.dict(os.environ, {'OPENAI_API_KEY': 'test-fixture'}), \
                 patch('addresses.open_photo', return_value=photo), \
                 patch('local_house_ocr._read_text', side_effect=responses), \
                 patch('house_number_vision.recognize_numbers', return_value={'number': '47', 'candidates': []}) as fallback:
                status, result = read_number({'image': 'test-image'})
                self.assertEqual((status, result['number']), (200, '47'))
                fallback.assert_called_once()

    def test_unreadable_photo_without_a_cloud_key_can_be_retried(self):
        with patch.dict(os.environ, {'OPENAI_API_KEY': ''}), \
             patch('addresses.open_photo', return_value=Image.new('RGB', (640, 480))), \
             patch('local_house_ocr._read_text', return_value=None):
            status, result = read_number({'image': 'test-image'})
        self.assertEqual(status, 503)
        self.assertIn('OPENAI_API_KEY', result['error'])
