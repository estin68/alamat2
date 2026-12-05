import json
import unittest
from unittest.mock import Mock, patch

from shapely.geometry import shape

from house_survey_fixture import AREA, coords, normalize_box, outline, projected_box
from house_survey_geometry import SurveyGeometry
from house_survey_google import agreed_street_marking, compare_literal, plate_literal
from house_survey_camera import reframe
from house_survey_reverse import at_reference_frontage, distinct_station, next_focus, recoverable_unknown_surface, reverse_step, tiny_registered_detail
from house_survey_search import Shot
from house_survey_view_leads import grouped_candidates, inherit_sources


class ReverseReadingTest(unittest.TestCase):
    def setUp(self):
        self.geo = SurveyGeometry(shape(AREA))
        target = outline(1, 0)
        self.home = {"id": target["id"], "seq": 1, "target": json.dumps(target),
                     "gate_result": "null", "result": json.dumps({"prediction": {"plate": "7777"}})}
        self.store = Mock()
        self.store.houses.return_value = [self.home]
        self.store.obstacles.return_value = []
        self.store.photo.side_effect = lambda _r, name, **kw: name.encode()
        self.provider = Mock(vision_model="fixture")
        self.provider.blind_read.return_value = ({"number": "42", "streetMarking": "J3"}, b"proof")
        self.provider.verify_plate_house.return_value = {"sameHouse": True, "surface": "door"}
        self.rows = []
        for i in range(1, 6):
            pose = {"pano": "P" if i < 4 else "Q", "point": coords(0 if i < 4 else 3, 0),
                    "heading": 0, "pitch": 0, "fov": 85 if i in (1, 4) else 40}
            self.rows.append({"seq": i, "role": "exterior" if i == 1 else "detail", "pose": json.dumps(pose),
                              "search": "{}", "state": "captured", "reading": json.dumps({"reason": "unreadable"}),
                              "filename": str(i), "digest": f"d{i}"})
        self.store.house_shots.return_value = self.rows
        first = json.loads(self.rows[0]["pose"])
        self.gate = normalize_box(projected_box(first, 0, 6, 6, .1, 1.4))
        self.mark = normalize_box(projected_box(first, 0, 16, .4, 1.4, .3))
        self.candidate = {"frame": 1, "literal": "42", "streetMarking": "J3", "surface": "door", "mount": "wall", "box": self.mark}
        self.signs = [self.candidate]
        self.prompts = []
        def inspect(kind, schema, prompt, frames):
            self.prompts.append(prompt)
            if kind == "reverse_identity":
                return {"references": [{"frame": 1, "gate": self.gate, "cue": "red gate"}]}
            return {"signs": self.signs, "next": None, "reason": "unreadable"}
        self.provider.inspect_reverse_frames.side_effect = inspect

    def step(self, state=None, exclude=()):
        return reverse_step(self.store, "run", "worker", self.provider, self.geo, self.home,
                            state or {"batchId": "batch"}, exclude_panos=exclude)

    def test_grounded_wall_and_blind_crop_are_independent_of_forecast(self):
        state, _, _ = self.step()
        self.assertEqual(state["reference"]["attempt"], 1)
        state, proof, exhausted = self.step(state)
        self.assertFalse(exhausted)
        self.assertEqual((proof["result"]["plate"], proof["result"]["streetMarking"]), ("42", "J3"))
        self.assertEqual((proof["attempt"], proof["sourceDigest"], proof["pano"], proof["crop"]), (1, "d1", "P", b"proof"))
        self.assertEqual(proof["reading"]["previous"]["reason"], "unreadable")
        self.assertNotIn("7777", "".join(self.prompts))

    def test_bin_and_disagreeing_blind_crop_cannot_promote(self):
        state, _, _ = self.step()
        self.candidate["mount"] = "movable"
        ignored, proof, _ = self.step(state)
        self.assertIsNone(proof)
        self.assertEqual(ignored["rejectedCandidates"][0]["reason"], "not_fixed")
        self.provider.blind_read.assert_not_called()
        self.candidate["mount"] = "wall"
        self.provider.blind_read.return_value = ({"number": "47"}, b"unreadable")
        self.assertIsNone(self.step(state)[1])

    def test_prefixed_house_number_and_separate_street_code(self):
        self.assertEqual(plate_literal("No. 16-J1"), "No. 16-J1")
        self.assertEqual(plate_literal("B44"), "B44")
        self.assertEqual(plate_literal("A-40"), "A-40")
        self.assertIsNone(plate_literal("JLN 3"))
        self.assertIsNone(plate_literal("Jalan 3"))
        self.assertNotEqual(compare_literal("A40"), compare_literal("40"))
        self.assertIsNone(agreed_street_marking("JLN 4", "Jalan 3"))
        self.candidate.update(literal="A40", streetMarking="JLN 3")
        self.provider.blind_read.return_value = ({"number": "A40", "streetMarking": "Jalan 3"}, b"independent")
        state, _, _ = self.step()
        state.update(readerVersion=1, visited=[1, 2, 3], leads=[{"attempt": 1, "possiblePlaque": True,
                                                               "region": self.mark, "fov": 12}])
        _, proof, _ = self.step(state)
        self.assertEqual((proof["attempt"], proof["result"]["plate"], proof["result"]["streetMarking"]), (1, "A40", "J3"))

    def test_all_archived_views_are_examined_before_recapturing_and_independent_stations_are_filtered(self):
        state, _, _ = self.step()
        self.signs.clear()
        with patch("house_survey_reverse.next_camera", return_value=None) as next_camera:
            state, _, _ = self.step(state)
            self.assertEqual(state["visited"], [1, 2, 3])
            state, _, _ = self.step(state)
            self.assertEqual(state["visited"], [1, 2, 3, 4, 5])
            next_camera.assert_not_called()
            self.assertTrue(self.step(state)[2])
        state, _, _ = self.step()
        state, _, _ = self.step(state, ["P"])
        self.assertEqual(state["visited"], [4, 5])
        self.assertFalse(distinct_station(self.geo, {"pano": "otherDate", "point": coords(.4, 0)},
                                          [{"pano": "P", "point": coords(0, 0)}]))

    def test_interrupted_capture_resumes_same_ordinal_without_new_charge(self):
        state, _, _ = self.step()
        self.rows.append({**self.rows[-1], "seq": 6, "state": "planned", "filename": None,
                          "search": json.dumps({"reverseBatch": "batch"})})
        self.store.recovered_photo.return_value = ("jpg", b"cached-native")
        self.step(state)
        self.provider.native_frame.assert_not_called()
        self.store.save_photo.assert_called_once_with("run", "worker", self.home["id"], 6, "jpg", b"cached-native",
                                                     capture_source="native")

    def test_fixed_wall_stays_linked_when_zoom_excludes_the_outer_gate(self):
        ref = Shot.from_row(self.rows[0])
        # Upper wall at the left post of the proven driveway. Narrow FOV aims above the actual gate.
        wall = [self.gate[0] + 14, self.gate[1] - 58, self.gate[0] + 24, self.gate[1] - 47]
        pose, focus = reframe(ref.pose, wall, 12)
        tight = Shot.from_row({**self.rows[1], "pose": json.dumps(pose)})
        self.assertTrue(at_reference_frontage(ref, self.gate, tight, focus))
        tight.pose = {**pose, "pano": "different"}
        self.assertFalse(at_reference_frontage(ref, self.gate, tight, focus))

    def test_qualified_old_candidate_replays_source_digest_and_geometry_without_whole_frame_reread(self):
        state, _, _ = self.step()
        state.update(readerVersion=2, visited=[1, 2, 3, 4, 5], rejectedCandidates=[{
            "attempt": 1, "sourceDigest": "d1", "literal": "42", "surface": "unknown",
            "reason": "unreadable", "box": self.mark}])
        self.provider.inspect_reverse_frames.reset_mock()
        state, proof, _ = self.step(state)
        self.provider.inspect_reverse_frames.assert_not_called()
        self.assertEqual((proof["result"]["plate"], proof["result"]["surface"], proof["result"]["mount"]), ("42", "door", "fixed"))
        self.assertFalse(recoverable_unknown_surface({**state["rejectedCandidates"][0], "mount": "movable"}))

    def test_an_uncertain_entrance_can_be_resolved_only_by_the_independent_facing_reader(self):
        state, _, _ = self.step()
        self.candidate["surface"] = "unknown"
        self.provider.verify_plate_house.return_value = {"sameHouse": False, "surface": "unknown"}
        ignored, proof, _ = self.step(state)
        self.assertIsNone(proof)
        self.assertEqual(ignored["rejectedCandidates"][-1]["reason"], "ownership_not_verified")
        self.provider.blind_read.assert_not_called()

    def test_saved_blank_literal_gets_two_blind_reads_and_physical_ownership(self):
        state, _, _ = self.step()
        self.provider.read_mounted_marker.return_value = {**self.candidate, "literal": "42"}
        prior = {"reference": state["reference"], "visited": [1, 2],
                 "visitedSources": {"1": "d1", "2": "invalid"},
                 "leads": [{"attempt": 1, "region": self.mark, "possiblePlaque": True, "fov": 12}],
                 "rejectedCandidates": [{"attempt": 1, "box": self.mark, "literal": None, "sourceDigest": "d1",
                                          "surface": "door", "reason":"unreadable"}]}
        stage = {"batchId": "later", "adaptiveRound": True, "priorStage": prior}
        state, proof, _ = self.step(stage)
        self.assertEqual(state["visited"], [1])
        self.assertEqual((proof["result"]["plate"], proof["result"]["blindLiteral"], proof["attempt"]), ("42", "42", 1))
        self.assertTrue(proof["result"]["ownershipVerified"])
        self.provider.blind_read.assert_called_once_with(b"1", self.mark)
        self.provider.read_mounted_marker.assert_called_once_with(b"1", self.mark)
        self.provider.verify_plate_house.assert_called_once()
        self.assertEqual(self.provider.inspect_reverse_frames.call_count, 1) # initial fixture gate only
        self.provider.read_mounted_marker.return_value = {**self.candidate, "literal": "47"}
        state, proof, _ = self.step(stage)
        self.assertIsNone(proof)
        self.assertEqual(state["rejectedCandidates"][-1]["reason"], "blind_read_disagreed")
        self.provider.read_mounted_marker.return_value = {**self.candidate, "mount": "movable"}
        self.assertIsNone(self.step(stage)[1])
        self.provider.read_mounted_marker.return_value = self.candidate
        self.provider.verify_plate_house.return_value = {"sameHouse": False, "surface": "gate"}
        self.assertIsNone(self.step(stage)[1])

    def test_prior_regions_merge_overlapping_zooms_but_keep_other_station(self):
        a = Shot.from_row(self.rows[0])
        pose, tight = reframe(a.pose, self.mark, 12)
        b = Shot.from_row({**self.rows[1], "pose": json.dumps(pose)})
        c = Shot.from_row({**self.rows[2], "pose": json.dumps({**pose, "pano": "other"})})
        leads = [{"attempt": n, "region": box} for n, box in ((1,self.mark),(2,tight),(3,tight))]
        kept = grouped_candidates(leads, {s.seq:s for s in (a,b,c)})
        self.assertEqual([l["attempt"] for l in kept], [2,3])

    def test_bonus_optical_exposure_requires_new_concrete_sign_on_sixth_photo(self):
        rows = [Shot.from_row({**self.rows[0], "seq": n, "search": json.dumps({"reverseBatch":"batch"})})
                for n in range(1, 7)]
        state = {"adaptiveRound":True, "batchId":"batch", "reference":{"attempt":1,"box": self.gate, "cue":"green gate"}}
        target = json.loads(self.home["target"])
        lead = {"attempt": 1, "region": self.mark, "fov": 10, "possiblePlaque": True}
        state["leads"] = [lead]
        self.assertIsNone(next_focus(self.geo, target, [], rows, state, [], 6, 6))
        state["leads"] = [{**lead,"attempt":6}]
        self.assertIsNotNone(next_focus(self.geo, target, [], rows, state, [], 6, 6))
        state["leads"].append(lead)
        self.assertIsNone(next_focus(self.geo, target, [], rows, state, [], 6, 6))
        self.assertIsNone(next_focus(self.geo, target, [], rows, state, [], 7, 6))

    def test_cross_camera_registration_crops_the_nominated_original_even_after_group_was_visited(self):
        state, _, _ = self.step()
        cross = {"kind": "cross_view","sourceAttempt":1,"sourceDigest":"d1","sourceBox":self.mark,
                 "attempt":4,"targetDigest":"d4"}
        state.update(adaptiveRound=True, recoverTargetAngles=True, recoveryAngleLeads=[cross],
                     visited=[1,2,3,4,5], checkedCrops=[{"attempt":3,"region":self.mark,"sourceDigest":"d3"}])
        pose = json.loads(self.rows[3]["pose"])
        box = normalize_box(projected_box(pose, 0, 16, .4, 1.4, .3))
        self.provider.inspect_reverse_frames.side_effect = lambda kind, schema, prompt, photos: {
            "box":box, "mount":"wall", "surface":"door", "observation":"门边的固定小牌可见。"}
        self.provider.read_mounted_marker.return_value = {**self.candidate,"box":box}
        state, _, exhausted = self.step(state)
        self.assertFalse(exhausted)
        self.assertEqual((state["registeredMarker"]["sourceDigest"],state["bestAttempt"]),("d4",4))
        state, proof, _ = self.step(state)
        self.assertEqual(proof["attempt"],4)
        self.assertEqual(proof["result"]["crossViewAnchor"]["anchorDigest"],"d1")
        self.provider.blind_read.assert_called_once_with(b"4",box)
        self.provider.native_frame.assert_not_called()

    def test_scoped_registered_detail_captures_once_then_finishes_on_its_actual_pixels(self):
        state, _, _ = self.step()
        base = json.loads(self.rows[3]["pose"])
        box = normalize_box(projected_box(base, 0,16,.4,1.4,.3))
        job = {"kind":"final_detail","sourceAttempt":1,"sourceDigest":"d1","sourceBox":self.mark,
               "attempt":4,"targetDigest":"d4","targetBox":box}
        state.update(finalDetailOnly=True, adaptiveRound=True, recoveryAngleLeads=[job])
        self.provider.inspect_reverse_frames.side_effect = lambda *args: {
            "box":None,"mount":"unknown","surface":"unknown","observation":"没有看清目标。"}
        _, _, done = self.step(dict(state))
        self.assertTrue(done)
        self.store.prepare_shot.assert_not_called()
        self.provider.inspect_reverse_frames.side_effect = lambda *args: {
            "box":box,"mount":"wall","surface":"door","observation":"墙上有一块小牌。"}
        state, _, done = self.step(state)
        self.assertFalse(done)
        args = self.store.prepare_shot.call_args.args
        idx, pose, search = args[3],args[5],args[6]
        self.assertEqual((idx,pose["pano"],pose["fov"],search["comparisonSource"]),(6,"Q",10,"d1"))
        self.rows.append({**self.rows[3],"seq":idx,"pose":json.dumps(pose),"search":json.dumps(search),
                         "filename":"6","digest":"d6"})
        self.provider.inspect_reverse_frames.side_effect = lambda *args: {
            "box":search["subjectBox"],"mount":"wall","surface":"door","observation":"放大可见墙牌。"}
        self.provider.read_mounted_marker.return_value = {**self.candidate, "box":search["subjectBox"]}
        state, proof, done = self.step(state)
        self.assertEqual((proof["attempt"],state["bestAttempt"],proof["result"]["crossViewAnchor"]["wideDigest"]),(6,6,"d4"))
        self.store.prepare_shot.assert_called_once()

        self.provider.blind_read.return_value = ({"number":None},b"crop")
        state, proof, done = self.step(state)
        self.assertTrue(done)
        self.assertIsNone(proof)
        self.assertEqual((state["bestAttempt"],state["finalDetailOutcome"]),(6,"unreadable"))
        self.store.prepare_shot.assert_called_once()

    def test_ordinary_run_can_finish_a_tiny_registered_sign_on_a_new_wide_camera(self):
        wide = Shot.from_row({**self.rows[3], "search": json.dumps({"action":"move","reverseBatch":"now"})})
        marker = {"region":[310,490,327,497], "anchorAttempt":1,"anchorDigest":"d1","anchorBox":self.mark}
        state = {"batchId":"now"}
        job = tiny_registered_detail(state,marker,wide,[wide])
        self.assertEqual((job["kind"],job["targetDigest"],job["targetBox"]),("final_detail","d4",marker["region"]))
        self.assertIsNone(tiny_registered_detail(state,marker,wide,[wide]*6))
        close, _ = reframe(wide.pose,marker["region"],10)
        saved = Shot.from_row({**self.rows[4],"pose":json.dumps(close)})
        self.assertIsNone(tiny_registered_detail(state,marker,wide,[wide,saved]))
