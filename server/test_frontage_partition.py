import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from shapely import coverage_is_valid
from shapely.geometry import Polygon, box, shape
from shapely.ops import unary_union

from frontage_partition import PartitionError, partition, saved_partitions
from map_range import edit_partition, map_range
from street_survey import inventory


class FrontagePartitionTest(unittest.TestCase):
    def setUp(self):
        self.vertices = [[101.93547, 2.76065], [101.93558, 2.760635],
                         [101.93555, 2.76051], [101.93543, 2.76053]]
        self.cuts = [[[101.935525, 2.760646], [101.935508, 2.76058], [101.93549, 2.76052]]]
        self.boundary = inventory()[3]

    def test_snaps_a_bent_divider_and_preserves_the_row(self):
        outline, pieces = partition(self.vertices, self.cuts, self.boundary)
        homes = list(map(shape, pieces))
        self.assertEqual(len(homes), 2)
        self.assertTrue(coverage_is_valid(homes))
        self.assertLess(unary_union(homes).symmetric_difference(shape(outline)).area, 1e-16)
        moved = [[[101.935538, 2.76064], [101.935536, 2.76058], [101.935513, 2.76052]]]
        _, second = partition(self.vertices, moved, self.boundary)
        self.assertNotEqual(pieces, second)
        self.assertTrue(coverage_is_valid(list(map(shape, second))))

    def test_rejects_crossing_dividers_and_an_outside_frame(self):
        crossing = [[[101.935493, 2.760645], [101.935529, 2.760514]]]
        with self.assertRaises(PartitionError):
            partition(self.vertices, [*self.cuts, *crossing], self.boundary)
        with self.assertRaises(PartitionError):
            partition(self.vertices, self.cuts, box(0, 0, 1, 1))
        with self.assertRaises(PartitionError):
            partition(self.vertices, [[[101.93550, 2.76061], [101.93549, 2.76059]]], self.boundary)

    def test_saved_rows_restore_in_neighborhood_preview_and_reject_stale_writes(self):
        query = {"address": "Taman Desa Temiang,70200"}
        request = {"id": str(uuid4()), "revision": 0, "street": None,
                   "vertices": self.vertices, "dividers": self.cuts}
        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / "test.sqlite3"
            with patch("map_range.registry_path", return_value=database), patch("map_range.entrance_references", return_value=[]):
                self.assertEqual(len(edit_partition({**request, "operation": "preview"})["parts"]), 2)
                self.assertFalse(database.exists())
                saved = edit_partition({**request, "operation": "save"})["saved"]
                self.assertEqual(saved["revision"], 1)
                with self.assertRaises(PartitionError):
                    edit_partition({**request, "operation": "save"})
                with self.assertRaises(PartitionError):
                    edit_partition({**request, "operation": "save", "id": str(uuid4())})
                result = map_range(query)
                houses = [item for item in result["geometry"]["features"] if item["properties"]["kind"] == "house"]
                manual = [item for item in houses if item["properties"].get("draftId") == saved["id"]]
                self.assertEqual(len(manual), 2)
                self.assertEqual(len(houses), result["totals"]["estimated"] + result["totals"]["mapped"])
                self.assertEqual(len(saved_partitions(database)), 1)
                self.assertLess(Polygon(self.vertices).symmetric_difference(
                    unary_union([shape(item["geometry"]) for item in manual])).area, 1e-16)
