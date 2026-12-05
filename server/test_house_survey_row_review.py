import unittest
from io import BytesIO
from unittest.mock import patch

from PIL import Image
from shapely.geometry import shape

from house_survey_google import GoogleSurvey, Tile, interpret_tile, world
from street_view_geometry import SIZE


def house(left, right, point, *, issue=None, evidence=""):
    return {
        "polygon": [point(left, 140), point(right, 140), point(right, 310), point(left, 310)],
        "roofPoint": point((left + right) / 2, 215),
        "road": [point(110, 375), point(310, 375)],
        "gateEdge": [point(left, 310), point(right, 310)],
        "doorEdge": [point(left, 230), point(right, 230)],
        "issue": issue,
        "evidence": evidence,
    }


class RowReviewTest(unittest.TestCase):
    def setUp(self):
        self.tile = Tile(*world(101.933, 2.761))
        self.provider = GoogleSurvey.__new__(GoogleSurvey)
        self.provider.map_key = "offline"
        self.first = {"coverage": "usable", "homes": [
            house(120, 300, lambda x, y: [x, y], issue="unresolved_row"),
        ]}
        with Image.new("RGB", (SIZE, SIZE), "white") as photo, BytesIO() as output:
            photo.putpixel((120, 140), (255, 0, 0))
            photo.save(output, "PNG")
            self.raw = output.getvalue()

    def inspect(self, replacements):
        def vision(kind, schema, prompt, photo, tokens, *, extra=None):
            if kind == "partition":
                self.assertIsNone(extra)
                return self.first
            self.assertEqual(kind, "partition_row")
            self.assertEqual(extra.size, (SIZE, SIZE))
            self.assertEqual(extra.getpixel((120, 140)), (255, 0, 0))
            self.assertLess(photo.width, SIZE)
            self.assertLess(photo.height, SIZE)
            px, py = next((x, y) for y in range(photo.height) for x in range(photo.width)
                          if photo.getpixel((x, y)) == (255, 0, 0))

            def crop_point(x, y):
                return [x - 120 + px, y - 140 + py]

            return {"homes": [house(left, right, crop_point, evidence=evidence)
                              for left, right, evidence in replacements]}

        with (patch.object(self.provider, "request", return_value=self.raw) as request,
              patch.object(self.provider, "vision", side_effect=vision) as model):
            proposals = self.provider.outlines(self.tile)
        self.assertEqual(request.call_count, 1)
        self.assertEqual([call.args[0] for call in model.call_args_list], ["partition", "partition_row"])
        return proposals

    def test_resolved_row_is_projected_from_crop_and_qualified_as_two_houses(self):
        left, right = self.inspect([
            (120, 210, "Visible party wall and separate west gate"),
            (210, 300, "Visible party wall and separate east gate"),
        ])
        boundary = self.tile.point([210, 140])
        self.assertIsNone(left["issue"])
        self.assertIsNone(right["issue"])
        self.assertEqual(left["refinedRow"], right["refinedRow"])
        self.assertAlmostEqual(shape(left["geometry"]).bounds[2], boundary[0], places=11)
        self.assertAlmostEqual(shape(right["geometry"]).bounds[0], boundary[0], places=11)

    def test_insufficient_or_conflicting_crop_keeps_the_whole_row(self):
        original = interpret_tile(self.tile, self.first)
        for replacements in (
            [(120, 210, "One gate")],
            [(120, 210, "West gate"), (210, 300, "")],
            [(120, 225, "West gate"), (210, 300, "East gate")],
            [(120, 160, "West gate"), (160, 200, "East gate")],
            [(135, 225, "West gate"), (225, 315, "East gate")],
        ):
            with self.subTest(replacements=replacements):
                self.assertEqual(self.inspect(replacements), original)

    def test_partial_row_review_preserves_meaningful_uncovered_geometry(self):
        left, right, gap = self.inspect([
            (120, 197, "Visible wall and first gate"),
            (197, 275, "Visible wall and second gate"),
        ])
        original, = interpret_tile(self.tile, self.first)
        frontages = shape(left["geometry"]).union(shape(right["geometry"]))
        remainder = shape(gap["geometry"])
        self.assertEqual(gap["issue"], "unresolved_row")
        self.assertAlmostEqual(remainder.intersection(frontages).area, 0, places=15)
        self.assertAlmostEqual(frontages.union(remainder).symmetric_difference(shape(original["geometry"])).area,
                               0, places=15)
