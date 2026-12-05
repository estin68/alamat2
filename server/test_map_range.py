import unittest
from itertools import combinations
from unittest.mock import patch

from shapely.geometry import MultiLineString, Point, box, mapping, shape
from shapely.ops import unary_union

from map_range import address_rows, attach_references, map_range, road_rows

STREET = "Jalan Desa Temiang 3"


class MapRangeTest(unittest.TestCase):
    def test_all_scopes_require_postcode(self):
        for address in ("Taman Desa Temiang", "Jalan Desa Temiang 3", "13 Jalan Desa Temiang 1"):
            with self.subTest(address=address):
                self.assertEqual(map_range({"address": address})["reason"], "missing_postcode")
        self.assertEqual(map_range({"address": "Jalan Desa Temiang 3, 70300"})["reason"], "conflicting_postcode")

    def test_road_scan_accepts_the_verified_jalan_6_names_without_duplicating_the_road(self):
        canonical = "Jalan Desa Temiang 11"
        with patch("map_range.raster_for", return_value=None):
            baseline = map_range({"address": f"{canonical}, 70200", "frontage": "satellite"})
            for label in ("Jalan Desa Temiang 6", "Jalan Desa Termiang 6"):
                with self.subTest(label=label):
                    alias = map_range({"address": f"{label}, Taman Desa Temiang, 70200", "frontage": "satellite"})
                    self.assertEqual(alias["status"], "ready")
                    self.assertEqual((alias["street"], alias["streetLabel"]), (canonical, label))
                    self.assertEqual(alias["geometry"], baseline["geometry"])
            self.assertEqual(map_range({"address": "Jalan Desa Temiang 6"})["reason"], "missing_postcode")

    def test_real_street_outlines_are_inside_the_red_line(self):
        with patch("map_range.entrance_references", return_value=[]):
            result = map_range({"address": "Jalan Desa Temiang 3, Taman Desa Temiang, 70200"})
        boundary = shape(result["boundary"]).buffer(1e-8)
        self.assertEqual(result["kind"], "street")
        features = result["geometry"]["features"]
        self.assertEqual({f["properties"]["side"] for f in features if f["properties"]["kind"] == "row"}, {"left", "right"})
        self.assertTrue(all(boundary.covers(shape(f["geometry"])) for f in features))
        south = [f for f in features if f["properties"].get("rowId") == "jalan-3-south-row"]
        self.assertEqual(sum(f["properties"]["kind"] == "row" for f in south), 1)
        self.assertTrue(any(f["properties"]["kind"] == "unresolved" for f in south))
        frontage = map_range({"address": "Taman Desa Temiang, 70200"})
        self.assertEqual(frontage["boundary"], result["boundary"])

    def test_locality_uses_unique_house_outlines_across_streets(self):
        with patch("map_range.entrance_references", return_value=[]):
            result = map_range({"address": "Taman Desa Temiang,70200"}, include_partitions=False)
        self.assertEqual(result["kind"], "locality")
        features = result["geometry"]["features"]
        houses = [item for item in features if item["properties"]["kind"] == "house"]
        self.assertGreater(len(houses), 30)
        self.assertGreater(result["streetsCovered"], 1)
        self.assertEqual(len(houses), result["totals"]["estimated"])
        self.assertEqual(len({item["properties"]["id"] for item in houses}), len(houses))
        rows = {item["properties"]["id"] for item in features if item["properties"]["kind"] == "row"}
        self.assertTrue(all(item["properties"]["rowId"] in rows for item in houses))
        limit = shape(result["boundary"]).buffer(1e-9)
        cells = [shape(item["geometry"]) for item in houses]
        self.assertTrue(all(cell.is_valid and limit.covers(cell) for cell in cells))
        self.assertTrue(all(a.intersection(b).area * 111_320 ** 2 <= .500001 for a, b in combinations(cells, 2)))

    def test_roadside_entrance_does_not_count_as_an_independent_house(self):
        with patch("map_range.entrance_references", return_value=[]):
            result = map_range({"address": f"{STREET}, 70200"})
        features = result["geometry"]["features"]
        pending = [feature for feature in features if feature["properties"]["kind"] == "unresolved"]
        labels = [feature for feature in features if feature["properties"]["kind"] == "review-label"]
        self.assertEqual(result["totals"]["mapped"], 0)
        self.assertEqual(len(labels), len(pending))
        for section, label in zip(pending, labels, strict=True):
            self.assertEqual(section["properties"]["label"], label["properties"]["label"])
            self.assertTrue(shape(section["geometry"]).covers(shape(label["geometry"])))

        entrance, = result["frontageReview"]["entrances"]
        marker, = [feature for feature in features if feature["properties"]["kind"] == "reviewed-entrance"]
        self.assertEqual(marker["properties"]["id"], entrance["id"])
        self.assertLess(shape(marker["geometry"]).distance(Point(entrance["point"])), 1e-8)
        a, b = (Point(view["lng"], view["lat"]) for view in entrance["views"])
        self.assertGreater(a.distance(b) * 111_320, 5)

    def test_street_preview_draws_one_nonoverlapping_polygon_per_estimate(self):
        with patch("map_range.entrance_references", return_value=[]):
            street = map_range({"address": f"{STREET}, 70200"})
            address = map_range({"address": f"13 {STREET}, 70200"})
        features = street["geometry"]["features"]
        homes = [feature for feature in features if feature["properties"]["kind"] == "house"]
        self.assertEqual(len(homes), 30)
        self.assertEqual(len(homes), street["totals"]["estimated"])
        self.assertEqual([feature["properties"]["ordinal"] for feature in homes], list(range(1, len(homes) + 1)))
        self.assertTrue(all(home["properties"]["estimated"] and home["properties"]["needsReview"] for home in homes))
        self.assertEqual(len({home["properties"]["id"] for home in homes}), len(homes))
        cells = [shape(home["geometry"]) for home in homes]
        for xy in ((101.935444, 2.7605895), (101.93578, 2.7605469), (101.93613, 2.760611)):
            self.assertEqual(sum(cell.covers(Point(xy)) for cell in cells), 1)
        self.assertTrue(all(cell.is_valid and cell.geom_type == "Polygon" for cell in cells))
        self.assertTrue(all(a.intersection(b).area < 1e-17 for a, b in combinations(cells, 2)))
        combined = unary_union(cells)
        for feature in features:
            if feature["properties"]["kind"] == "unresolved":
                self.assertLess(combined.intersection(shape(feature["geometry"])).area, 1e-17)
        self.assertEqual(address["totals"]["estimated"], 0)
        self.assertNotEqual(address["reason"], "bracketed")

    def test_reviewed_outline_counts_once_and_replaces_its_pending_area(self):
        footprint = box(101.934301, 2.760843, 101.934353, 2.760899)
        references = [{"number": "88", "addressId": "checked-house", "approachStreet": STREET,
                       "point": [101.93433, 2.760896], "footprint": mapping(footprint)}]
        with patch("map_range.entrance_references", return_value=[]):
            baseline = map_range({"address": f"{STREET}, 70200"})
        with patch("map_range.entrance_references", return_value=references):
            result = map_range({"address": f"{STREET}, 70200"})
        features = result["geometry"]["features"]
        houses = [feature for feature in features if feature["properties"]["kind"] == "house"]
        house, = [feature for feature in houses if not feature["properties"]["estimated"]]
        self.assertEqual(result["totals"]["mapped"], 1)
        self.assertLess(result["totals"]["estimated"], baseline["totals"]["estimated"])
        self.assertEqual(len(houses), result["totals"]["mapped"] + result["totals"]["estimated"])
        self.assertEqual(house["properties"]["id"], "checked-house")
        self.assertEqual(house["properties"]["label"], "实读 88")
        outline = shape(house["geometry"])
        self.assertLess(outline.symmetric_difference(footprint).area, 1e-16)
        for feature in features:
            properties = feature["properties"]
            if properties["kind"] == "unresolved" or properties.get("estimated"):
                self.assertLess(outline.intersection(shape(feature["geometry"])).area, 1e-16)

    def setUp(self):
        self.paths = MultiLineString([[(0, 0), (100, 0)]])
        self.roofs = [(f"{side}:{i}", box(i * 6, min(5 * side, 14 * side), (i + 1) * 6, max(5 * side, 14 * side)), None)
                      for side in (1, -1) for i in range(7)]
        self.rows = self.make_rows([])

    def make_rows(self, junctions):
        return road_rows(self.paths, junctions, self.roofs, box(0, -20, 100, 20))

    def resolve(self, readings, rows=None):
        rows = self.rows if rows is None else rows
        refs = [{"number": number, "point": Point(x, y)} for number, x, y in readings]
        return address_rows(rows, self.paths, attach_references(rows, self.paths, refs), "13", Point(21, 0))

    def test_five_consecutive_houses_bracket_a_target_in_reverse_order(self):
        rows, anchors, inferred, reason = self.resolve([("17", 9, -5), ("9", 33, -5)])
        self.assertEqual(reason, "bracketed")
        self.assertEqual([ref["number"] for ref in anchors], ["9", "17"])
        self.assertEqual(len(rows[0].roofs), 5)
        self.assertEqual(inferred, "-1:3")

    def test_one_anchor_or_a_junction_keeps_the_target_pending(self):
        rows, anchors, inferred, reason = self.resolve([("17", 9, -5)])
        self.assertEqual(reason, "missing_neighbors")
        self.assertEqual([row.side for row in rows], [-1])
        self.assertEqual([ref["number"] for ref in anchors], ["17"])
        self.assertIsNone(inferred)
        junction_rows = self.make_rows(list(MultiLineString([[(21, -20), (21, 0)]]).geoms))
        _, _, inferred, reason = self.resolve([("17", 9, -5), ("9", 33, -5)], junction_rows)
        self.assertIsNone(inferred)
        self.assertNotEqual(reason, "bracketed")

    def test_only_even_readings_point_to_the_opposite_side(self):
        rows, anchors, inferred, reason = self.resolve([("14", 15, -5), ("12", 21, -5)])
        self.assertEqual(reason, "opposite_parity")
        self.assertEqual([row.side for row in rows], [1])
        self.assertEqual({ref["number"] for ref in anchors}, {"12", "14"})
        self.assertIsNone(inferred)

    def test_count_mismatch_does_not_infer_a_door(self):
        _, _, inferred, reason = self.resolve([("17", 9, -5), ("9", 39, -5)])
        self.assertEqual(reason, "uncertain_frontage")
        self.assertIsNone(inferred)
