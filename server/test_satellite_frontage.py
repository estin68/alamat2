import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import PropertyMock, patch

import numpy as np
import rasterio
from rasterio.windows import Window
from PIL import Image
from shapely.geometry import LineString, MultiLineString, Point, Polygon, box, mapping, shape

from map_range import exclusive_frontages, feature, frontage_junctions, map_range, satellite_inventory, share_house_wall
from roof_divisions import DEPTHS, RoofOpening, analyse_strip, complete_openings, corner_eave, junction_cuts_roof
from satellite_frontage import (Frontage, FrontageObservation, Mosaic, Raster, capture_versions, outline_between,
                                raster_for, reviewed_corner, roadside_support, street_cells)
from score_satellite_frontage import prediction_houses, score
from terrace_rhythm import FRACTIONS, Rhythm, Wall, measured_walls, repeated_divisions

STREET = "Jalan Desa Temiang 3"


class SatelliteFrontageTest(unittest.TestCase):
    def test_projection_keeps_a_clipped_house_valid_when_a_sliver_collapses(self):
        roof = Polygon(box(0, 0, 10, 10).exterior.coords, [box(1e-11, 4, 3, 6).exterior.coords])
        self.assertTrue(roof.is_valid)
        def geographic(p):
            return {"lng": 101 + p.x * 1e-5, "lat": 2 + p.y * 1e-5}
        projected = shape(feature(roof, geographic, kind="house")["geometry"])
        self.assertTrue(projected.is_valid)
        self.assertAlmostEqual(projected.area / 1e-10, roof.area, places=5)

    def test_visible_dividers_are_shared_and_stop_at_missing_pixels(self):
        strip = np.full((len(DEPTHS), 260, 4), (108, 108, 108, 255), np.uint8)
        lane = np.full(260, len(DEPTHS))
        mapped = np.zeros(strip.shape[:2], bool)
        self.assertFalse(analyse_strip(strip, lane, mapped)[0])
        uniform = analyse_strip(strip, lane, ~mapped)[0]
        self.assertTrue(uniform)
        self.assertFalse(any(choices or openings for _, _, choices, openings in uniform))
        for i in range(9):
            left = 16 + i * 24
            strip[19:98, left:left + 24, :3] = [(210, 175, 159), (110, 100, 86), (190, 130, 109)][i % 3]
        rows, *edges = analyse_strip(strip, lane, mapped)
        intervals = [c for _, _, choices, _ in rows for c in choices]
        self.assertGreaterEqual(len(intervals), 6)
        y, x = np.indices(strip.shape[:2])
        grid = np.dstack((x * .25, y * .25))
        (a, b, _), (_, c, _) = next((u, v) for u, v in zip(intervals[:-1], intervals[1:]) if u[1] == v[0])
        left, right = (outline_between(lo, hi, grid, *edges) for lo, hi in ((a, b), (b, c)))
        self.assertEqual(left.intersection(right).area, 0)
        self.assertGreater(left.boundary.intersection(right.boundary).length, 8)
        strip[:, 118:136, 3] = 0
        spans = analyse_strip(strip, lane, mapped)[0]
        self.assertTrue(spans)
        self.assertTrue(all(stop < 118 or start >= 136 for start, stop, _, _ in spans))
        strip[:, :, 3] = 0
        self.assertFalse(analyse_strip(strip, lane, mapped)[0])

    def test_mosaic_preserves_holes_and_fills_them_from_a_second_image(self):
        with tempfile.TemporaryDirectory() as folder:
            grid = {"zoom": 20, "left": 134217718, "top": 134217718, "width": 20, "height": 20}
            first = np.full((20, 20, 4), (100, 50, 12, 255), np.uint8)
            first[5:12, 5:12, 3] = 0
            rasters = []
            for name, pixels in (("a", first), ("b", np.full_like(first, [20, 30, 40, 255]))):
                root = Path(folder, name)
                root.mkdir()
                Image.fromarray(pixels).save(root / "satellite.png")
                rasters.append(Raster(root / "manifest.json", grid))
            lng, lat = rasters[0].lonlat(grid["left"] + 8.5, grid["top"] + 8.5)
            self.assertFalse(rasters[0].footprint.covers(Point(lng, lat)))
            mosaic = Mosaic(rasters)
            self.assertTrue(mosaic.footprint.covers(Point(lng, lat)))
            sample = mosaic.sample(np.zeros((1, 1)), np.zeros((1, 1)), lambda point: {"lng": lng, "lat": lat})
            self.assertEqual(sample[0, 0].tolist(), [20, 30, 40, 255])

    def test_large_tiled_capture_reads_across_block_edges_and_preserves_alpha(self):
        grid = {"zoom": 21, "left": 268435000, "top": 268435000, "width": 7346, "height": 6706}
        with tempfile.TemporaryDirectory() as folder:
            manifest = Path(folder, "manifest.json")
            manifest.write_text(json.dumps({"state": "complete", "stages": [{"mode": "satellite", "grid": grid}]}))
            with rasterio.open(manifest.with_name("satellite.tif"), "w", driver="GTiff", width=grid["width"],
                               height=grid["height"], count=4, dtype="uint8", tiled=True, compress="deflate",
                               blockxsize=256, blockysize=256, sparse_ok=True) as image:
                rgb = np.full((4, 4, 4), 255, np.uint8)
                rgb[0, :, :2] = 15
                rgb[0, :, 2:] = 95
                image.write(rgb, window=Window(254, 512, 4, 4))
            with patch.dict("os.environ", {"ALAMAT_FRONTAGE_CAPTURE": folder}):
                versions = capture_versions()
                with patch.object(Raster, "footprint", new_callable=PropertyMock, side_effect=AssertionError("off-site decode")):
                    self.assertIsNone(raster_for(box(50, 50, 51, 51), versions))
                mosaic = raster_for(box(-1, -1, 1, 1), versions)
            r, = mosaic.rasters
            lng, lat = r.lonlat(grid["left"] + 256, grid["top"] + 513.5)
            self.assertTrue(mosaic.footprint.covers(Point(lng, lat)))
            self.assertFalse(mosaic.footprint.covers(Point(*r.lonlat(grid["left"] + 260, grid["top"] + 514))))
            point = np.zeros((1, 1))
            rgba = mosaic.sample(point, point, lambda p: {"lng": lng, "lat": lat})
            self.assertEqual(rgba[0, 0].tolist(), [55, 255, 255, 255])

    def test_broken_tiff_falls_back_to_usable_png(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "manifest.json")
            grid = {"zoom": 20, "left": 134217718, "top": 134217718, "width": 20, "height": 20}
            path.write_text(json.dumps({"state": "complete", "stages": [{"mode": "satellite", "grid": grid}]}))
            path.with_name("satellite.tif").write_bytes(b"truncated")
            Image.new("RGBA", (20, 20), (200, 20, 10, 255)).save(path.with_name("satellite.png"))
            with patch.dict("os.environ", {"ALAMAT_FRONTAGE_CAPTURE": folder}):
                r, = raster_for(box(-1, -1, 1, 1)).rasters
            self.assertEqual(r.path.suffix, ".png")

    def test_palette_png_coverage_and_sampler_agree_for_multiple_transparent_colors(self):
        with tempfile.TemporaryDirectory() as folder:
            manifest = Path(folder, "manifest.json")
            pixels = Image.new("P", (3, 3))
            pixels.putpalette([255, 0, 0, 0, 255, 0, 0, 0, 255])
            pixels.putdata([0, 1, 2] * 3)
            pixels.save(manifest.with_name("satellite.png"), transparency=bytes([0, 255, 0]))
            grid = {"zoom": 20, "left": 134217718, "top": 134217718, "width": 3, "height": 3}
            image = Raster(manifest, grid)
            for col, alpha in enumerate((0, 255, 0)):
                lng, lat = image.lonlat(grid["left"] + col + .5, grid["top"] + 1.5)
                self.assertEqual(image.footprint.covers(Point(lng, lat)), bool(alpha))
                point = np.zeros((1, 1))
                sample = image.sample(point, point, lambda p: {"lng": lng, "lat": lat})
                self.assertEqual(sample[0, 0, 3], alpha)

    def test_large_png_opens_once_for_coverage_and_repeated_road_windows(self):
        with tempfile.TemporaryDirectory() as folder:
            manifest = Path(folder, "manifest.json")
            Image.new("RGBA", (1800, 1400), (112, 44, 9, 255)).save(manifest.with_name("satellite.png"))
            grid = {"zoom": 20, "left": 134217718, "top": 134217718, "width": 1800, "height": 1400}
            image = Raster(manifest, grid)
            with patch("satellite_frontage.rasterio.open", wraps=rasterio.open) as opens:
                self.assertTrue(image.footprint.equals(image.bounds))
                for x, y in ((1200, 1050), (31, 512), (168, 1300)):
                    lng, lat = image.lonlat(grid["left"] + x, grid["top"] + y)
                    point = np.zeros((1, 1))
                    sample = image.sample(point, point, lambda p: {"lng": lng, "lat": lat})
                    self.assertEqual(sample[0, 0].tolist(), [112, 44, 9, 255])
                self.assertEqual(opens.call_count, 1)

    def test_front_street_owns_a_roof_and_unknown_spans_exclude_it(self):
        home = Frontage("row", 10., box(0, 0, 6, 15), 1., 4., False)
        back = Frontage("row", 12., box(0, 0, 6, 15), 3., 2., False)
        pending = Frontage("row", 14., box(4, 0, 16, 15), 0., 4., True)
        items = [("lane", back), ("road", pending), ("road", home)]
        priority = {"road": (False, False), "lane": (True, True)}
        selected = exclusive_frontages(items, priority)
        self.assertEqual([(name, item.pending) for name, item, _ in selected], [("road", False), ("road", True)])
        self.assertEqual(selected[0][2].intersection(selected[1][2]).area, 0)
        self.assertEqual(selected[1][2].area, 150)

    def test_connected_row_keeps_corner_homes_with_the_correct_street(self):
        # The side street sees across the same roofs. Its isolated high
        # contrast supports a cut but provides no evidence of a frontage row.
        viewpoint = Frontage("cross-row", 12., box(0, 0, 18, 6), 1.9, 3., False)
        row = [Frontage("front-row", i * 6 + 3, box(i * 6, 0, (i + 1) * 6, 18), .9, 6., False)
               for i in range(4)]
        selected = exclusive_frontages([("side", viewpoint), *(("front", roof) for roof in row)],
                                       {"side": (False, False), "front": (False, False)})
        self.assertEqual([(name, outline.area) for name, _, outline in selected], [("front", 108.)] * 4)

        duplicates = [("side", viewpoint)] * 4
        selected = exclusive_frontages([*duplicates, *(("front", roof) for roof in row)],
                                       {"side": (False, False), "front": (False, False)})
        self.assertEqual([(name, outline.area) for name, _, outline in selected], [("front", 108.)] * 4)
        selected = exclusive_frontages([("side", viewpoint), ("front", row[1]),
                                         *(("front", roof) for roof in row)],
                                       {"side": (False, False), "front": (False, False)})
        self.assertEqual([(name, outline.area) for name, _, outline in selected], [("front", 108.)] * 4)
        redundant_vertex = Polygon([(6, 0), (9, 0), (12, 0), (12, 18), (6, 18)])
        equivalent = Frontage(row[1].row, row[1].station, redundant_vertex, .9, 6., False)
        self.assertTrue(equivalent.outline.equals(row[1].outline))
        selected = exclusive_frontages([("side", viewpoint), ("front", equivalent),
                                         *(("front", roof) for roof in row)],
                                       {"side": (False, False), "front": (False, False)})
        self.assertEqual([(name, outline.area) for name, _, outline in selected], [("front", 108.)] * 4)
        self.assertFalse(share_house_wall(box(0, 0, 5, 8), box(5, 8, 11, 16)))

    def test_recovered_roof_requires_neighbors_left_on_its_own_street_after_clipping(self):
        measured = [Frontage("row", x + 3, box(x, 0, x + 6, 18), 1., 4., False)
                    for x in (6, 12, 18)]
        recovered = Frontage("row", 3., box(0, 0, 6, 18), .6, 4., False, (9., 15., 21.))
        proposals = [("front", item) for item in [*measured, recovered]]
        priorities = {"front": (False, True), "side": (False, False)}
        selected = exclusive_frontages(proposals, priorities)
        self.assertEqual([item.station for _, item, _ in selected], [3., 9., 15., 21.])
        duplicate = Frontage("row", 8.75, measured[0].outline, 1., 4., False)
        selected = exclusive_frontages([*proposals, ("front", duplicate)], priorities)
        self.assertEqual([(item.station, item.pending) for _, item, _ in selected],
                         [(3., False), (8.75, False), (15., False), (21., False)])

        # Losing the first neighbor, or only the wall shared with it,
        # invalidates the recovered roof while retaining a review span.
        for incoming in (box(6, 0, 12, 18), box(6, 0, 6.5, 18)):
            side = Frontage("other", 9., incoming, 1., 4., False)
            selected = exclusive_frontages([*proposals, ("side", side)], priorities)
            self.assertFalse(any(name == "front" and item.station == 3. and not item.pending
                                 for name, item, _ in selected))
            self.assertTrue(any(name == "front" and item.pending and outline.covers(recovered.outline)
                                for name, item, outline in selected))

    def test_both_scopes_count_the_same_unique_geometries_and_report_partial_coverage(self):
        boundary = box(101.933, 2.760, 101.935, 2.762)
        road = LineString([(101.9332, 2.761), (101.9348, 2.761)])
        roads = {key: [{"geometry": mapping(road), "properties": {"class": access}}]
                 for key, access in ((STREET, "residential"), ("osm:test", "service"))}
        image = type("Coverage", (), {"resolution": .149, "footprint": box(101.932, 2.759, 101.9344, 2.763)})()
        proposals = [Frontage("0", x, box(x, 4, x + 6, 19), 1., 4., False) for x in (-18, -12)]
        proposals.append(Frontage("0", 0, box(0, 4, 10, 19), 0., 4., True))
        satellite_inventory.cache_clear()
        self.addCleanup(satellite_inventory.cache_clear)
        with patch("map_range.inventory", return_value=(roads, {}, [], boundary, [])), \
                patch("map_range.raster_for", return_value=Mosaic([image])), patch("map_range.capture_versions", return_value=()), \
                patch("map_range.street_cells", return_value=proposals) as scan, \
                patch("map_range.frontage_review_rows", side_effect=AssertionError("reference leak")), \
                patch("map_range.saved_partitions", side_effect=AssertionError("saved boundaries leak")):
            single = map_range({"address": f"{STREET}, 70200", "frontage": "satellite"})
            estate = map_range({"address": "Taman Desa Temiang, 70200", "frontage": "satellite"})
        self.assertEqual(scan.call_count, 2)
        def houses(result):
            return {f["properties"]["id"]: f["geometry"] for f in result["geometry"]["features"]
                    if f["properties"]["kind"] == "house"}
        self.assertEqual(houses(single), houses(estate))
        self.assertEqual(len(houses(estate)), 2)
        for result in (single, estate):
            self.assertEqual(result["totals"], {"mapped": 0, "estimated": 2, "unresolved": 1})
            self.assertTrue(0 < result["satelliteScan"]["coverage"] < 1)
            missing, = [shape(f["geometry"]) for f in result["geometry"]["features"]
                        if f["properties"]["kind"] == "missing-imagery"]
            self.assertTrue(all(missing.intersection(shape(g)).area == 0 for g in houses(result).values()))
            # Projecting the red-line boundary to metres and back has sub-mm roundoff.
            self.assertTrue(box(*result["bounds"]).buffer(1e-10).covers(missing))

    def test_street_resolution_uses_only_its_own_imagery(self):
        other = "Jalan Desa Temiang 7"
        roads = {name: [{"geometry": mapping(LineString([(101.933, lat), (101.934, lat)])),
                         "properties": {"class": "residential"}}] for name, lat in ((STREET, 2.76), (other, 2.763))}
        boundary = box(101.932, 2.759, 101.935, 2.764)
        images = [type("Coverage", (), {"resolution": resolution, "footprint": box(101.932, lat - .001, 101.935, lat + .001)})()
                  for resolution, lat in ((.149, 2.76), (.298, 2.763))]
        satellite_inventory.cache_clear()
        self.addCleanup(satellite_inventory.cache_clear)
        with patch("map_range.inventory", return_value=(roads, {}, [], boundary, [])), \
                patch("map_range.raster_for", return_value=Mosaic(images)), patch("map_range.street_cells", return_value=[]):
            for name, expected in ((STREET, .149), (other, .298)):
                result = map_range({"address": f"{name}, 70200", "frontage": "satellite"})
                self.assertEqual(result["satelliteScan"]["metersPerPixel"], expected)

    def test_missing_raster_does_not_substitute_vector_houses(self):
        satellite_inventory.cache_clear()
        self.addCleanup(satellite_inventory.cache_clear)
        with patch("map_range.raster_for", return_value=None):
            result = map_range({"address": f"{STREET}, 70200", "frontage": "satellite"})
        self.assertEqual(result["totals"]["estimated"], 0)
        self.assertEqual(result["satelliteScan"]["coverage"], 0)
        self.assertIsNone(result["satelliteScan"]["metersPerPixel"])
        self.assertTrue(box(*result["bounds"]).covers(shape(result["geometry"]["features"][-1]["geometry"])))
        self.assertEqual([f["properties"]["kind"] for f in result["geometry"]["features"]], ["road", "missing-imagery"])

    def test_repeated_marks_near_a_competing_road_need_building_support(self):
        road = LineString([(0, 0), (20, 0)])
        parking_bay = box(0, 3, 6, 9)
        self.assertFalse(roadside_support(parking_bay, road, box(7, 3, 12, 9)))
        self.assertTrue(roadside_support(parking_bay, road, box(0, 3, 6, 9)))
        self.assertTrue(roadside_support(box(0, 8, 6, 14), road, box(9, 8, 14, 14)))

    def test_reviewed_corner_measures_a_visible_edge_instead_of_using_the_entry_as_a_boundary(self):
        width = 168
        strip = np.full((len(DEPTHS), width, 4), (28, 96, 32, 255), np.uint8)
        front, rear = np.full(width, 20), np.full(width, 96)
        neighbors = [(20, 44, 1.), (44, 68, 1.), (68, 92, 1.), (92, 116, 1.)]
        for measured in (136, 145):
            strip[:, :measured, :3] = (185, 150, 125)
            strip[:, measured:, :3] = (28, 96, 32)
            result = reviewed_corner(strip, front, rear, neighbors, 127, (False, True))
            self.assertIsNotNone(result)
            left, right, outer, _, _, previous = result
            self.assertEqual((left, outer, previous), (116, right, None))
            self.assertLessEqual(abs(right - measured), 2)
        strip[:, :, :3] = (150, 150, 150)
        self.assertIsNone(reviewed_corner(strip, front, rear, neighbors, 127, (False, True)))

    def test_corner_eave_uses_the_visible_roof_when_foliage_hides_the_outer_front(self):
        strip = np.full((len(DEPTHS), 60, 4), (115, 115, 115, 255), np.uint8)
        front = np.full(60, 28)
        front[30:45] = 8
        self.assertEqual(corner_eave(strip, front, 8, 44)[40], 8)
        strip[:36, 30:45, :3] = (42, 98, 48)
        fitted = corner_eave(strip, front, 8, 44)
        np.testing.assert_array_equal(fitted[30:45], np.full(15, 28))
        np.testing.assert_array_equal(front[30:45], np.full(15, 8))

    def test_site_observation_changes_only_the_matched_row_and_side(self):
        road = MultiLineString([[(0, 0), (40, 0)]])

        class RasterStub:
            def sample(self, x, y, coordinate):
                return np.full((*x.shape, 4), 255, np.uint8)

        choices = [(8, 42, [(12, 36, 1.)], []), (70, 125, [(75, 99, 1.)], [])]
        with patch("satellite_frontage.analyse_strip", return_value=(choices, np.full(160, 12), np.full(160, 70),
                                                                   np.zeros(160), np.zeros(160))):
            cells = street_cells(road, RasterStub(), None, box(-5, -40, 45, 40), lambda _: {1: set(), -1: set()},
                                 LineString(), LineString(), Polygon(), observations=[FrontageObservation(0, 1, 7., 10., False)])
        self.assertEqual({item.row for item in cells if not item.pending}, {"0-1-0-70", "0--1-0-8", "0--1-0-70"})

    def test_observed_primary_approach_beats_a_competing_side_road(self):
        roof = box(0, 0, 6, 15)
        measured = Frontage("side-row", 12., roof, 5., 3., False)
        observed = Frontage("front-row", 15., roof, .8, 6., False, checked_approach=True)
        selected = exclusive_frontages([("side", measured), ("front", observed), ("front", observed)],
                                       {"side": (False, False), "front": (False, False)})
        self.assertEqual([(name, item.checked_approach, geom.area) for name, item, geom in selected], [("front", True, 90.)])

    def test_t_junction_on_opposite_side_does_not_hide_a_visible_row(self):
        frontage = LineString([(-20, 0), (20, 0)])
        opposite = LineString([(3, -20), (3, 0)])
        same_side = LineString([(3, 0), (3, 20)])
        outline = box(0, 4, 6, 19)
        self.assertTrue(roadside_support(outline, opposite, Polygon(), frontage))
        self.assertFalse(roadside_support(outline, same_side, Polygon(), frontage))
        slanted = LineString([(0, 0), (20, 6)])
        roof = box(-8, 3, -2, 18)
        self.assertFalse(roadside_support(roof, slanted, Polygon(), frontage))
        self.assertTrue(roadside_support(roof, LineString([(0, 0), (20, -6)]), Polygon(), frontage))

    def test_periodic_sections_keep_an_independent_house_in_the_gap(self):
        strip = np.full((len(DEPTHS), 510, 4), (98, 98, 98, 255), np.uint8)
        lane = np.full(510, len(DEPTHS))
        mapped = np.ones(strip.shape[:2], bool)
        near_end = (0, 18, .9)
        in_gap = (145, 166, .95)
        overlapping = (52, 76, .8)
        pairs = [(16, 40), (40, 64), (64, 88), (277, 301), (301, 325), (325, 349)]
        repeated = [(Wall(a, 1., 0., 0.), Wall(b, 1., 0., 0.)) for a, b in pairs]
        with patch("roof_divisions.split_run", return_value=[near_end, overlapping, in_gap]), \
                patch("roof_divisions.repeated_divisions", return_value=repeated):
            [(first, last, cells, openings)], *_ = analyse_strip(strip, lane, mapped)
        self.assertIn((0, 16, .9), cells)
        self.assertIn(in_gap, cells)
        self.assertNotIn(overlapping, cells)

    def test_repeated_skylights_do_not_divide_a_continuous_roof(self):
        n = 320
        strip = np.full((len(DEPTHS), n, 4), (103, 103, 103, 255), np.uint8)
        strip[:16, :, :3] = 65
        strip[96:, :, :3] = 65
        mapped = np.zeros(strip.shape[:2], bool)
        mapped[16:96] = True
        for col in range(12, n - 2, 24):
            strip[48:62, col:col + 3, :3] += 24
        rows, *_ = analyse_strip(strip, np.full(n, 101), mapped)
        self.assertTrue(rows)
        self.assertFalse(any(choices or openings for _, _, choices, openings in rows))

        # Valid walls on one end of the same spectral window cannot turn
        # a long run of isolated skylights into neighbors.
        for col in (12, 36, 60):
            strip[16:96, col:col + 3, :3] = 127
        rows, *_ = analyse_strip(strip, np.full(n, 101), mapped)
        cells = [cell for _, _, choices, _ in rows for cell in choices]
        self.assertEqual(len(cells), 2)
        self.assertTrue(all(right <= 63 for _, right, _ in cells))

        for col in range(12, n - 2, 24):
            strip[16:96, col:col + 3, :3] = 103
            strip[48:62, col:col + 3, :3] = 163
        rows, *_ = analyse_strip(strip, np.full(n, 101), mapped)
        self.assertTrue(rows)
        self.assertFalse(any(choices or openings for _, _, choices, openings in rows))

    def test_visible_single_roof_can_join_two_divisions_or_end_at_a_junction(self):
        choices = [(28, 52, 1.), (52, 76, 1.), (76, 100, 1.), (124, 148, 1.)]
        readable = np.zeros(160, bool)
        readable[[100, 124]] = True
        eaves = np.full(160, 18.)
        roof_cover = np.ones(160)
        interior = RoofOpening(100, 124, .6, ((76, 100), (124, 148)), None)
        end = RoofOpening(8, 28, .6, ((28, 52), (52, 76), (76, 100)), 8)

        def detect(junction):
            return complete_openings(8, 158, choices, junction, readable, eaves, roof_cover)

        self.assertEqual(detect((True, False)), [interior, end])
        self.assertEqual(detect((False, False)), [interior])
        # Uniform paving can satisfy the material check. It has no local eaves.
        eaves[106:119] = 0
        self.assertEqual(detect((True, False)), [end])
        eaves[106:119] = 18
        roof_cover[116] = 0
        self.assertEqual(detect((False, False)), [])
        roof_cover[116] = 1
        readable[124] = False
        self.assertEqual(detect((False, False)), [])

    def test_only_an_intersecting_road_provides_terminus_evidence(self):
        line = LineString([(0, 0), (40, 0)])
        raster = type("Raster", (), {"sample": lambda self, x, y, _: np.full((*x.shape, 4), 255, np.uint8)})()
        no_junction = (False, False)
        near_start = (True, False)
        for branch, expected, through_roof in [
            (LineString([(0, 4), (6, 4)]), [no_junction, no_junction], [False, False]),
            (LineString([(0, 0), (0, 4), (-30, 4)]), [near_start, no_junction], [False, False]),
            (LineString([(0, 0), (0, 35)]), [near_start, no_junction], [True, False]),
            (LineString([(0, 0), (0, -35)]), [no_junction, near_start], [False, True]),
        ]:
            with patch("satellite_frontage.analyse_strip", return_value=([], None, None, None, None)) as analyse:
                street_cells(MultiLineString([line]), raster, None, box(-50, -50, 50, 50),
                             lambda road: frontage_junctions(road, [branch]), branch, branch, Polygon())
                self.assertEqual([call.kwargs["junction_ends"] for call in analyse.call_args_list], expected)
                front, rear = np.full(16, 16), np.full(16, 96)
                self.assertEqual([junction_cuts_roof(10, 0, front, rear, call.kwargs["road_pixels"])
                                  for call in analyse.call_args_list], through_roof)

    def test_repeated_walls_prefer_supported_roof_seams_to_strong_porch_edges(self):
        n = 260
        x = np.arange(n)[None, :]
        seams = [23, 48, 73, 98, 123, 148, 173, 198, 223, 248]
        offset = abs(FRACTIONS[:, None] - .52) * 6.
        band = np.full((len(FRACTIONS), n), .4)
        for index, seam in enumerate(seams):
            if index != 5:
                band += 2.4 * np.exp(-.5 * ((x - seam - offset) / 1.5) ** 2)
            # Similar-width porches can have a stronger short line at mid-lot.
            band[:8] += 3.2 * np.exp(-.5 * ((x - seam - 11) / 1.4) ** 2)
        front, rear = np.full(n, 13), np.full(n, 87)
        cells = repeated_divisions(band.astype(np.float32), front, rear, 8, n, .25, (4., 11.))
        self.assertGreaterEqual(len(cells), 8)
        for left, right in cells:
            self.assertIn(right.column - left.column, range(22, 29))
            self.assertLessEqual(min(abs(left.column - seam) for seam in seams), 2)
            self.assertLessEqual(min(abs(right.column - seam) for seam in seams), 2)

    def test_same_wall_can_retain_two_pitches_until_the_row_is_linked(self):
        columns = np.arange(280)
        near = np.full(len(columns), 16)
        far = np.full(len(columns), 90)
        offsets = np.zeros(len(FRACTIONS))
        full = Rhythm(24., 12., .27, .9, offsets)
        local = Rhythm(40., 20., .41, .9, offsets)
        energy = np.full(len(columns), .4)
        energy[60] = 2.1
        band = np.zeros((len(FRACTIONS), len(columns)), np.float32)
        readable = np.ones(len(columns), bool)
        with patch("terrace_rhythm.detect_rhythm", side_effect=lambda _, a, b, *args: full if b - a > 200 else local), \
                patch("terrace_rhythm.wall_profile", side_effect=lambda model, _: (model.phase, 0., 0., energy, readable)):
            walls = measured_walls(band, near, far, 0, len(columns), .25, (4., 11.))
        self.assertEqual({item.period for item in walls if item.wall.column == 60}, {24., 40.})

    def test_scoring_reports_missing_split_crossed_and_one_to_one_matches(self):
        refs = [box(0, 0, 6, 10), box(6, 0, 12, 10), box(12, 0, 18, 10)]
        guesses = [box(0, 0, 3, 10), box(3, 0, 10, 10), box(20, 0, 26, 10)]
        result = score(guesses, refs)
        self.assertEqual(result["predictionsInReferenceArea"], 2)
        self.assertEqual(result["missedReferenceHouses"], [3])
        self.assertEqual(result["splitReferenceHouses"], [1])
        self.assertEqual(result["predictionsCrossingNeighbors"], [2])
        self.assertEqual(score([refs[0], refs[0]], refs)["iouAtLeastHalf"], 1)

    def test_scoring_requires_machine_predictions_and_filters_estate_by_street(self):
        other = "Jalan Desa Temiang 7"
        def cell(name):
            row = f"{name}/row-0--1-0-81"
            return {"type": "Feature", "geometry": mapping(box(0, 0, 1, 1)),
                    "properties": {"kind": "house", "id": f"{row}/1", "rowId": row, "estimated": True, "street": name}}
        raw = {"type": "FeatureCollection", "features": [cell(other), cell(STREET)]}
        self.assertEqual(len(prediction_houses(raw, STREET)), 1)
        self.assertEqual(len(prediction_houses({**raw, "frontageSource": "satellite", "street": None}, STREET)), 1)
        with self.assertRaises(ValueError):
            prediction_houses({**raw, "frontageSource": "satellite", "street": other}, STREET)
        manual = {"type": "FeatureCollection", "features": [dict(cell(STREET), properties={
            "kind": "house", "rowId": "partition/example", "estimated": True, "street": STREET})]}
        for document in (manual, {"geometry": manual, "frontageReview": {}, "status": "ready", "kind": "street"},
                         {"type": "FeatureCollection", "features": [dict(cell(STREET), properties={"reference": 1})]}):
            with self.assertRaises(ValueError):
                prediction_houses(document, STREET, single_street_export=True)

    def test_empty_and_pending_only_single_street_exports_count_every_reference_as_missed(self):
        pending = {"type": "Feature", "geometry": mapping(box(0, 0, 3, 1)),
                   "properties": {"kind": "unresolved", "street": STREET}}
        refs = [box(i, 0, i + 1, 1) for i in range(3)]
        for features in ([], [pending]):
            predictions = prediction_houses({"type": "FeatureCollection", "features": features}, STREET, True)
            result = score(predictions, refs)
            self.assertEqual(result["streetPredictions"], 0)
            self.assertEqual(result["missedReferenceHouses"], [1, 2, 3])
        with self.assertRaises(ValueError):
            prediction_houses({"type": "FeatureCollection", "features": [pending]}, "Jalan Desa Temiang 9", True)

    def test_legacy_missing_imagery_road_id_identifies_which_street_had_no_predictions(self):
        other = "Jalan Desa Temiang 13"
        features = [{"type": "Feature", "properties": {"kind": "road", "id": f"{other}/road"},
                     "geometry": mapping(LineString([(0, 0), (1, 0)]))},
                    {"type": "Feature", "properties": {"kind": "missing-imagery", "id": "missing-0"},
                     "geometry": mapping(box(0, 0, 1, 1))}]
        archived = {"type": "FeatureCollection", "features": features}
        with self.assertRaisesRegex(ValueError, "this street"):
            prediction_houses(archived, STREET, single_street_export=True)
        self.assertEqual(prediction_houses(archived, other, single_street_export=True), [])
