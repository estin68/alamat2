import json
import unittest
from unittest.mock import Mock

from shapely.geometry import shape

from house_survey_fixture import AREA, coords, normalize_box, outline, projected_box
from house_survey_gate_resolution import duplicate_gate_pairs, reconcile_gate_pair
from house_survey_geometry import SurveyGeometry


class GatePairTest(unittest.TestCase):
    def setUp(self):
        self.geo = SurveyGeometry(shape(AREA))
        self.homes, self.shots = [], {}
        self.members = []
        for order, x in [(1, 0), (2, 9)]:
            target = outline(order, x)
            home = {"id": target["id"], "seq": order, "target": json.dumps(target), "result": "null", "entrance": None}
            self.homes.append(home)
            pose = {"pano": f"pano{order}", "heading": 0, "fov": 100, "pitch": 0, "point": coords(2 + order, 0)}
            def gate_at(position):
                return normalize_box(projected_box(pose, position, 6, 3.0, 0, 1.2))
            # Two nearby pano stations pointed at the SAME physical gate during their initial surveys.
            shot = {"seq": 1, "role": "exterior", "pose": json.dumps(pose), "filename": f"{order}.jpg",
                    "digest": f"digest{order}", "search": json.dumps({"gateBox": gate_at(0)}),
                    "reading": json.dumps({"reason": "occluded"})}
            self.shots[home["id"]] = [shot]
            self.members.append({"order": order, "cue": f"Gate with pattern {chr(96 + order)}",
                                 "observations": [{"frame": order, "gate": gate_at(x)}]})
        self.store = Mock()
        self.store.houses.return_value = self.homes
        self.store.house_shots.side_effect = lambda run, home: self.shots[home]
        self.store.photo.side_effect = lambda run, filename, **kw: filename.encode()
        self.provider = Mock(vision_model="test-model")
        self.provider.reconcile_gate_views.return_value = {
            "distinctAdjacentEntrances": True, "members": self.members, "explanation": "Two independent gates."}
        self.provider.find_frontage_sign.side_effect = lambda raw, box, cue: {
            "literal": "42" if raw == b"1.jpg" else "40", "surface": "door", "box": [330, 400, 350, 425],
            "mount": "wall" if raw == b"1.jpg" else "movable"}
        self.provider.verify_plate_house.return_value = {"sameHouse": True, "surface": "door"}
        self.provider.blind_read.return_value = ({"number": "42"}, b"blind-crop")

    def reconcile(self):
        return reconcile_gate_pair(self.store, "run", self.provider, self.geo, *self.homes)

    def test_geographic_duplicate_triggers_distinct_gate_review_and_blind_read(self):
        self.assertEqual(list(duplicate_gate_pairs(self.store, "run", self.homes)), [tuple(self.homes)])
        first, second = (entry for entry in self.reconcile().values())
        self.assertEqual(first["resolution"]["distinctGateCount"], 2)
        self.assertEqual(first["resolution"]["sourceDigest"], "digest1")
        self.assertEqual(first["result"]["plate"], "42")
        self.assertEqual(first["crop"], b"blind-crop")
        self.assertEqual(first["reading"]["previous"]["reason"], "occluded")
        self.assertEqual(first["entrance"]["basis"]["gate"]["method"], "distinct_gate_ray")
        self.assertIsNone(second["result"])
        second_shot = self.shots[self.homes[1]["id"]][0]
        second_shot["search"] = json.dumps({"gateBox": self.members[1]["observations"][0]["gate"]})
        self.assertEqual(list(duplicate_gate_pairs(self.store, "run", self.homes)), [])

    def test_repeated_single_gate_is_not_a_second_gate_and_does_not_confirm_a_sign(self):
        shot = self.shots[self.homes[1]["id"]][0]
        self.members[1]["observations"][0]["gate"] = json.loads(shot["search"])["gateBox"]
        self.assertTrue(all(o["resolution"]["status"] == "unresolved" for o in self.reconcile().values()))
        self.provider.find_frontage_sign.assert_not_called()

    def test_cannot_claim_a_neighbors_confirmed_number_or_disagree_with_blind_read(self):
        self.homes[1]["result"] = json.dumps({"plate": "42", "ownershipVerified": True})
        first_id = self.homes[0]["id"]
        self.assertIsNone(self.reconcile()[first_id]["result"])
        self.homes[1]["result"] = "null"
        self.provider.blind_read.return_value = ({"number": "47"}, b"other-crop")
        self.assertIsNone(self.reconcile()[first_id]["result"])
