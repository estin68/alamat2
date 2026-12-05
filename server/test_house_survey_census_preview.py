import unittest
from copy import deepcopy

from shapely.geometry import shape

from house_survey_census import reviewed_plan, segments, solve_segment
from house_survey_census_preview import census_preview
from house_survey_fixture import coords, outline, rectangle
from house_survey_store import encode, partition_preview
from test_house_survey_census import scenario


class CensusPreviewTest(unittest.TestCase):
    def test_paused_incomplete_window_keeps_gap_and_remaining_candidate(self):
        geo, inventory, _, _, _ = scenario(
            rectangle(-1, 5, 65, 25)
        )
        start = coords(-1, 7)
        checked = outline(1, 8)
        pending = outline(2, 55)
        proposals = [*inventory, checked, pending]
        rows = segments(geo, proposals)
        self.assertEqual(len(rows), 2)
        first = next(row for row in rows if row.core().covers(geo.local_point(checked["anchor"])))
        checkpoint = ((0, encode(proposals)),)
        incomplete = {"complete": False, "houses": [], "reason": "synthetic occlusion"}
        area_json, start_json = encode(geo.area.__geo_interface__), encode(start)
        preliminary = partition_preview("google", area_json, start_json, checkpoint)
        result = census_preview(area_json, start_json, checkpoint,
                                ((first.key(), encode(incomplete)),), preliminary)
        self.assertEqual(len(result), 2)
        candidate, gap = result
        self.assertEqual(candidate["geometry"], pending["geometry"])
        self.assertIsNone(candidate["issue"])
        self.assertEqual(gap["issue"], "uncertain_outline")
        self.assertEqual(gap["reason"], "synthetic occlusion")
        self.assertTrue(geo.area.covers(shape(gap["geometry"])))
        self.assertFalse(any(item.get("order") or item.get("gateBoundary") for item in result))
        self.assertEqual(len(preliminary["outlines"]), 2)

    def test_duplicate_gate_reconciles_to_the_same_evidence_as_final_plan(self):
        geo, inventory, row, views, outcome = scenario()
        start = coords(0, 11)
        result = solve_segment(row, outcome, views)
        first = result["houses"][0]
        duplicate = deepcopy(first)
        duplicate["id"] = "f" * 32
        result["overlapHouses"].append(duplicate)
        area_json, start_json = encode(geo.area.__geo_interface__), encode(start)
        checkpoint = ((0, encode(inventory)),)
        result_json = ((row.key(), encode(result)),)
        preview = census_preview(area_json, start_json, checkpoint, result_json, {"outlines": []})
        final, _, _ = reviewed_plan(geo, start, geo.plan(inventory, start), [(row, result)])
        preview_homes = {home["id"]: home["gateBoundary"]["views"] for home in preview if "gateBoundary" in home}
        self.assertEqual(preview_homes, {home["id"]: home["gateBoundary"]["views"] for home in final})
        self.assertEqual(len(preview_homes), 3)

    def test_pending_candidate_can_cross_already_checked_core(self):
        geo, inventory, row, _, _ = scenario(rectangle(-1, 5, 35, 25))
        start = coords(0, 11)
        area_json, start_json = encode(geo.area.__geo_interface__), encode(start)
        checkpoint = ((0, encode(inventory)),)
        result = ((row.key(), encode({"complete": False, "houses": []})),)
        preliminary = {"outlines": [{"id": "candidate", "issue": None, "geometry": rectangle(21, 8, 31, 20)}]}
        candidate, _ = census_preview(area_json, start_json, checkpoint, result, preliminary)
        candidate_area = shape(candidate["geometry"])
        self.assertEqual(candidate["id"], "candidate")
        self.assertFalse(candidate_area.covers(shape(rectangle(22, 9, 23, 19))))
        self.assertTrue(candidate_area.covers(shape(rectangle(26, 9, 29, 19))))
        self.assertEqual(preliminary["outlines"][0]["geometry"], rectangle(21, 8, 31, 20))
