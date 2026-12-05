import unittest
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from shapely.geometry import shape

from house_survey import SurveyService
from house_survey_camera import CameraAction, CameraView, ViewAssessment, reframe
from house_survey_fixture import coords, outline, rectangle
from house_survey_gate_resolution import read_suspect_marker, registered_gatepost
from house_survey_geometry import SurveyGeometry
from house_survey_lessons import camera_guidance, reflect_one
from house_survey_search import HouseInspection
from house_survey_store import SurveyStore, atomic_bytes, encode, parsed


class GatepostInspectionTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.store = SurveyStore(root / "test.sqlite3", root / "evidence")
        self.area = rectangle(-5, 4, 6, 25)
        self.start = coords(-4, 6)
        self.target = outline(1, 0)
        self.house = self.target["id"]
        self.geo = SurveyGeometry(shape(self.area))
        self.pose = {"pano": "wide", "point": coords(0, -4), "heading": 0,
                     "pitch": -4, "fov": 62, "viewAngle": "frontal"}
        self.marker = [874, 480, 893, 498]
        self.overview = b"separately surveyed gate"
        digest = sha256(self.overview).hexdigest()
        self.run = self.store.create("gatepost-inspection-01", "google", self.area, self.start)
        _, self.owner = self.store.claim()
        self.target["gateBoundary"] = {"run": self.run, "cue": "red gate joined to its right concrete post", "views": [
            {"pose": self.pose, "sha256": digest, "leftPost": [320, 640], "rightPost": [876, 646]}]}
        atomic_bytes(self.store.evidence / self.run / "frontage" / digest, self.overview)
        self.store.plan(self.run, self.owner, ([self.target], [], []))
        self.store.prepare_shot(self.run, self.owner, self.house, 1, "exterior", self.pose)
        self.store.save_photo(self.run, self.owner, self.house, 1, "jpg", b"wide")
        self.store.finish_capture(self.run, self.owner, self.house, None)
        self.store.phase(self.run, self.owner, "read")
        self.store.begin_rounds(self.run, self.owner)
        self.store.finish_gate(self.run, self.owner, self.house,
                               {"reason": "wrong_house", "plate": None, "attempt": 1}, None)
        self.store.begin_second_round(self.run, self.owner)
        self.store.save_inspection(self.run, self.owner, self.house, {"stage": "gate", "round": 2})
        self.provider = Mock(vision_model="gpt-6.2-sol")
        self.provider.verify_plate_house.return_value = {"sameHouse": True, "surface": "gate"}
        self.candidate = {"reason": "wrong_house", "box": self.marker, "surface": "gate", "belongs": False}

    def test_camera_events_survive_reopen_without_duplicates_or_house_results(self):
        detail = {"model": "gpt-6.2-sol", "tool": "check_view_and_direct_camera", "action": "native", "fov": 21}
        for kind in ("tool_called", "tool_output", "tool_output"):
            self.store.record_camera_event(self.run, self.owner, self.house, "call-1", kind, detail)
        fresh = SurveyStore(self.store.path, self.store.evidence)
        home, = fresh.snapshot(self.run)["houses"]
        self.assertEqual([e["kind"] for e in home["cameraEvents"]], ["tool_called", "tool_output"])
        self.assertTrue(all(e["fov"] == 21 for e in home["cameraEvents"]))
        self.assertIsNone(home["effective"]["plate"])

    def test_live_action_is_scoped_to_the_current_lease_and_tool(self):
        def activity():
            return self.store.snapshot(self.run)["cameraActivity"]

        def expect(action):
            self.assertEqual(activity(), {"houseId": self.house, "action": action})

        self.store.dispatch(self.run, self.owner, "plate", house=self.house)
        expect("plate")
        tool = {"tool": "check_view_and_direct_camera", "model": "gpt-6.2-sol", "action": "move"}
        self.store.record_camera_event(self.run, self.owner, self.house, "call-1", "tool_called", tool)
        self.store.dispatch(self.run, self.owner, "native_photo", house=self.house)
        expect("move")
        self.store.record_camera_event(self.run, self.owner, self.house, "call-1", "tool_output", tool)
        self.store.record_camera_event(self.run, self.owner, self.house, "call-1", "tool_called", tool)
        self.assertIsNone(activity())
        self.store.dispatch(self.run, self.owner, "plate_crop", house=self.house)
        expect("plate_crop")
        self.store.control(self.run, "pause")
        self.assertIsNone(activity())
        self.store.release(self.run, self.owner)
        self.store.control(self.run, "resume")
        _, owner = self.store.claim()
        self.assertIsNone(activity())
        self.store.dispatch(self.run, owner, "photo", house=self.house)
        expect("photo")

    def inspection(self):
        row, = self.store.houses(self.run)
        return HouseInspection(self.store, self.run, self.owner, self.provider, self.geo, self.target, [], row, 2)

    def test_rejected_camera_command_reopens_same_photo_and_survives_resume(self):
        self.store.prepare_shot(self.run, self.owner, self.house, 2, "gate", self.pose)
        self.store.save_photo(self.run, self.owner, self.house, 2, "jpg", b"wide gate view")
        request = {"kind": "native", "region": [100, 200, 900, 700], "fov": 10, "station": None}

        def correct(**inputs):
            self.assertEqual(inputs["feedback"]["reason"], "outside_frame")
            self.assertEqual(inputs["frames"][0][0], b"wide gate view")
            return CameraAction.model_validate({**request, "fov": inputs["feedback"]["minimumFov"]})

        self.provider.repair_camera_action.side_effect = correct
        inspection = self.inspection()
        inspection.state["options"] = []
        with patch.object(inspection, "can_reframe", return_value=True):
            self.assertTrue(inspection.follow_camera_request(inspection.shots[-1], request))
        self.provider.native_frame.assert_not_called()

        resumed = self.inspection()
        resumed.state["options"] = []
        self.assertFalse(resumed.follow_camera_request(resumed.shots[-2], request))
        self.provider.repair_camera_action.assert_called_once()
        self.provider.native_frame.return_value = ("jpg", b"photo from the corrected angle")
        resumed.take_photo(resumed.shots[-1])
        home, = SurveyStore(self.store.path, self.store.evidence).snapshot(self.run)["houses"]
        first, second = home["cameraSteps"]
        self.assertEqual(first["result"]["reason"], "outside_frame")
        self.assertTrue(second["repair"])
        self.assertEqual(second["result"]["photo"]["fov"], first["result"]["minimumFov"])
        self.assertEqual(second["result"]["photo"]["sha256"], sha256(b"photo from the corrected angle").hexdigest())

    def test_registered_post_admits_the_border_marker_only_in_its_original_panorama(self):
        self.assertIsNone(self.geo.opening(self.target, self.pose, self.marker, "gate", [], whole_sign=True))
        self.assertIsNotNone(registered_gatepost(self.target, self.pose, self.marker))
        self.assertIsNone(registered_gatepost(self.target, self.pose, [930, 480, 953, 498]))
        self.assertIsNone(registered_gatepost(self.target, {**self.pose, "pano": "neighbor"}, self.marker))

    def test_engine_uses_model_optical_action_without_a_human_recheck(self):
        self.store.prepare_shot(self.run, self.owner, self.house, 2, "gate", self.pose)
        self.store.save_photo(self.run, self.owner, self.house, 2, "jpg", b"original gate view")
        _, close_marker = reframe(self.pose, self.marker, 10)
        first = ViewAssessment(state="different_house", surface="gate", opening=None, plaque=self.marker,
                               number="17/34", street_marking=None, cue="gatepost")
        second = first.model_copy(update={"plaque": close_marker, "number": None})
        zoom = CameraAction(kind="native", region=self.marker, station=None, fov=10)
        done = CameraAction(kind="finish_surface", region=None, station=None, fov=None)
        self.provider.choose_survey_action.side_effect = [(first, zoom), (second, done)]
        self.provider.blind_read.side_effect = [
            ({"number": "17/34", "streetMarking": None}, b"blurred crop"),
            ({"number": "17/J4", "streetMarking": None}, b"sharp crop"),
        ]
        self.provider.read_mounted_marker.return_value = {
            "literal": "17", "streetMarking": "J4", "mount": "gatepost", "surface": "gate", "box": close_marker}
        self.provider.native_frame.return_value = ("jpg", b"real closeup")
        with patch.object(HouseInspection, "options", return_value=[]):
            for _ in range(4):
                self.inspection().step()
        snapshot = self.store.snapshot(self.run)["houses"][0]
        self.assertEqual(snapshot["result"]["plate"], "17")
        self.assertEqual(snapshot["result"]["streetMarking"], "J4")
        wide, detail = snapshot["shots"][-2:]
        self.assertEqual(wide["reading"]["zoom"]["reason"], "unreadable")
        self.assertEqual((detail["role"], detail["pose"]["fov"], detail["search"]["basedOn"]), ("detail", 10, 2))
        self.assertEqual(self.store.zoom_photo(self.run, detail["reading"]["zoom"]["filename"]), b"sharp crop")
        frames = self.provider.choose_survey_action.call_args_list[0].kwargs["frames"]
        self.assertEqual(frames[1][0], self.overview)
        self.provider.native_frame.assert_called_once()

    def prepare_partial_capture(self):
        self.store.prepare_shot(self.run, self.owner, self.house, 2, "gate", self.pose)
        self.store.save_photo(self.run, self.owner, self.house, 2, "jpg", b"same household")
        self.provider.blind_read.return_value = ({"number": None, "visiblePrefix": "29"}, b"saved crop")
        self.provider.read_mounted_marker.return_value = {
            "literal": None, "visiblePrefix": "293", "mount": "gatepost", "surface": "gate", "box": self.marker}
        observation = ViewAssessment(state="blurred", surface="gate", opening=None, plaque=self.marker,
                                      number=None, street_marking=None, cue="gatepost")
        finish = CameraAction(kind="finish_surface", region=None, station=None, fov=None)
        move = CameraAction(kind="move", region=None, station=1, fov=16)
        self.provider.choose_survey_action.side_effect = [(observation, finish), (observation, move)]
        self.provider.native_frame.return_value = ("jpg", b"another camera")
        return {**self.pose, "pano": "oblique", "point": coords(2, -4), "viewAngle": "oblique"}

    def test_owned_partial_number_triggers_a_new_panorama_and_survives_an_obstruction(self):
        alternate = self.prepare_partial_capture()
        self.provider.inspect_reverse_frames.return_value = {"box": None, "mount": "unknown", "surface": "unknown"}
        with patch.object(HouseInspection, "options", return_value=[self.pose, alternate]):
            for _ in range(5):
                self.inspection().step()
        home, = self.store.snapshot(self.run)["houses"]
        self.assertIsNone(home["effective"]["plate"])
        self.assertEqual(home["effective"]["visiblePrefix"], "29")
        self.assertTrue(home["result"]["ownershipVerified"])
        self.assertEqual(home["result"]["attempt"], 2)
        wide, side = home["shots"][-2:]
        self.assertEqual(wide["reading"]["zoom"]["visiblePrefix"], "29")
        self.assertEqual((side["search"]["action"], side["search"]["basedOn"], side["pose"]["pano"]),
                         ("partial_angle", 2, "oblique"))
        self.assertEqual(side["reading"]["reason"], "occluded")
        self.assertEqual(self.provider.choose_survey_action.call_args.kwargs["stations"][0]["station"], 1)
        self.provider.native_frame.assert_called_once()

    def test_rerun_preserves_owned_partial_read_with_its_photo_and_crop(self):
        alternate = self.prepare_partial_capture()
        self.provider.inspect_reverse_frames.return_value = {"box": None, "mount": "unknown", "surface": "unknown"}
        with patch.object(HouseInspection, "options", return_value=[self.pose, alternate]):
            for _ in range(5):
                self.inspection().step()
        self.store.finish_predictions(self.run, self.owner, {})
        self.store.release(self.run, self.owner, done=True)
        old = self.store.snapshot(self.run)["houses"][0]
        service = SurveyService(self.store, lambda _: self.provider)
        with patch("house_survey.require_live_mode"):
            child = service.rerun(self.run, {"requestId": "repeat-known-read"})
        house, = child["houses"]
        self.assertEqual(child["parentId"], self.run)
        self.assertTrue(house["readDone"])
        self.assertEqual(house["effective"]["visiblePrefix"], "29")
        self.assertEqual(house["result"]["reusedFrom"], self.run)
        shot = house["shots"][1]
        self.assertEqual(shot["sha256"], old["shots"][1]["sha256"])
        self.assertEqual(self.store.photo(child["id"], shot["filename"]), b"same household")
        self.assertEqual(self.store.zoom_photo(child["id"], shot["reading"]["zoom"]["filename"]), b"saved crop")

        archive = self.store.evidence / self.run / "zoom" / shot["reading"]["zoom"]["filename"]
        atomic_bytes(archive, b"modified evidence")
        with patch("house_survey.require_live_mode"):
            damaged = service.rerun(self.run, {"requestId": "repeat-damaged-proof"})
        self.assertFalse(damaged["houses"][0]["readDone"])
        self.assertEqual(damaged["houses"][0]["shots"], [])

    def complete_partial_read(self):
        alternate = self.prepare_partial_capture()
        self.provider.inspect_reverse_frames.return_value = {"box": None, "mount": "unknown", "surface": "unknown"}
        with patch.object(HouseInspection, "options", return_value=[self.pose, alternate]):
            for _ in range(5):
                self.inspection().step()
        self.store.finish_predictions(self.run, self.owner, {})
        self.store.release(self.run, self.owner, done=True)
        return self.store.snapshot(self.run)["houses"][0]

    def test_weaker_or_conflicting_recheck_keeps_the_verified_crop_and_its_house_result(self):
        old = self.complete_partial_read()
        saved = old["shots"][1]["reading"]["zoom"]
        result = old["result"]
        for value, reason in (("2", "partial_plate"), ("28", "partial_plate"), ("289", "confirmed")):
            with self.subTest(value=value):
                plate = value if reason == "confirmed" else None
                record = {**saved, "reason": reason, "literal": plate,
                          "visiblePrefix": value if reason == "partial_plate" else None}
                self.store.save_zoom(self.run, self.house, 2, record, b"different crop",
                                     verified_result={**result, **record, "plate": plate})
                new, = self.store.snapshot(self.run)["houses"]
                self.assertEqual(new["effective"]["visiblePrefix"], "29")
                self.assertEqual(new["shots"][1]["reading"]["zoom"], saved)
                self.assertEqual(new["result"], result)
        self.assertEqual(self.store.zoom_photo(self.run, saved["filename"]), b"saved crop")

    def test_partial_recheck_can_confirm_a_full_number_without_an_archived_gate_registration(self):
        old = self.complete_partial_read()
        box = old["shots"][1]["reading"]["box"]
        with self.store.write() as db:
            db.execute("UPDATE survey_shots SET search=? WHERE run=? AND house=? AND seq=1",
                       (encode({"gateBox": [325, 490, 875, 641]}), self.run, self.house))
        self.provider.blind_read.return_value = ({"number": "29A"}, b"clear crop")
        self.provider.read_mounted_marker.return_value = {
            "literal": "29A", "streetMarking": None, "surface": "gate", "mount": "gatepost", "box": box}
        service = SurveyService(self.store, lambda _: lambda _dispatch: self.provider)
        with patch("house_survey_gate_resolution.registered_gatepost", return_value=None):
            revised = service.zoom_plate(self.run, self.house, 2)["houses"][0]
        self.assertEqual(revised["effective"]["plate"], "29A")
        self.assertEqual(revised["shots"][1]["reading"]["zoom"]["literal"], "29A")
        self.assertEqual(self.provider.verify_plate_house.call_args.args[3], b"wide")

    def test_a_confirmed_photo_zoom_can_supply_an_anchor_and_keeps_the_optical_original(self):
        marker = [477, 472, 523, 510]
        self.store.save_reading(self.run, self.owner, self.house, 1, {
            "reason": "unreadable", "surface": "gate", "box": marker, "belongs": True,
        })
        self.store.finish_reading(self.run, self.owner, self.house,
                                  {"reason": "unreadable", "plate": None, "attempt": 1}, None)
        self.store.finish_predictions(self.run, self.owner, {})
        self.store.release(self.run, self.owner, done=True)
        pose = {**self.pose, "fov": 22}
        optical = CameraView(pose, ("jpg", b"optical frame"), "fixture", marker)
        self.provider.focused_plate.return_value = ({"box": marker, "state": "visible", "surface": "gate",
                                                    "agrees": True, "literal": "29"}, b"close crop")
        service = SurveyService(self.store, lambda _: lambda _dispatch: self.provider)
        with (patch.object(service, "direct_plate", return_value=(optical, b"wide", lambda _pose, _box: True)),
              patch.object(service, "refresh_completed_predictions", wraps=service.refresh_completed_predictions) as refresh):
            revised = service.zoom_plate(self.run, self.house, 1)["houses"][0]
        self.assertEqual(revised["effective"]["plate"], "29")
        self.assertTrue(revised["result"]["ownershipVerified"])
        self.assertTrue(revised["result"]["readsAgreed"])
        self.assertEqual(revised["shots"][0]["reading"]["reason"], "unreadable")
        detail = revised["shots"][0]["reading"]["zoom"]["detail"]
        self.assertEqual(self.store.frontage_photo(self.run, detail["sha256"]), b"optical frame")
        refresh.assert_called_once()

    def test_rerun_keeps_a_human_correction_with_its_original_photo(self):
        self.complete_partial_read()
        service = SurveyService(self.store, lambda _: self.provider)
        review = {"action": "corrected", "literal": "29A", "attempt": 2, "note": "checked the original"}
        decided = service.review(self.run, self.house, review)["run"]["houses"][0]
        self.assertEqual(decided["effective"]["plate"], "29A")
        with patch("house_survey.require_live_mode"):
            child = service.rerun(self.run, {"requestId": "repeat-reviewed-read"})
        house, = child["houses"]
        self.assertTrue(house["readDone"])
        self.assertEqual(house["effective"]["plate"], "29A")
        self.assertEqual(house["result"]["reusedFrom"], self.run)
        self.assertEqual(house["reviews"][-1]["note"], "checked the original")
        self.assertNotEqual(house["reviews"][-1]["id"], decided["reviews"][-1]["id"])
        self.assertEqual(self.store.photo(child["id"], house["shots"][1]["filename"]), b"same household")

    def test_gate_pair_updates_location_without_overwriting_either_households_read(self):
        old = self.complete_partial_read()
        neighbor = outline(2, 9)
        with self.store.write() as db:
            db.execute("INSERT INTO survey_houses (run,id,seq,target) VALUES (?,?,?,?)",
                       (self.run, neighbor["id"], 2, encode(neighbor)))
        self.store.save_review(self.run, neighbor["id"], {"action": "corrected", "literal": "29B"}, None)
        self.store.queue_saved_gate_check(self.run)
        _, owner = self.store.claim()
        homes = self.store.houses(self.run)
        for literal in ("28", "29B"):
            updates = {home["id"]: {"resolution": {"status": "distinct", "attempt": 2}} for home in homes}
            updates[self.house].update(
                result={"reason": "confirmed", "plate": literal, "attempt": 2, "model": "test", "captureSource": "native"},
                reading={"literal": literal}, crop=b"conflicting crop")
            self.store.save_gate_pair(self.run, owner, homes, literal, updates, first_round=False)
        first, second = self.store.snapshot(self.run)["houses"]
        self.assertEqual(first["effective"]["visiblePrefix"], "29")
        self.assertEqual(first["shots"][1]["reading"]["zoom"], old["shots"][1]["reading"]["zoom"])
        self.assertEqual(first["gateResult"]["gateResolution"]["status"], "distinct")
        self.assertEqual(second["effective"]["plate"], "29B")

    def test_conflicting_same_panorama_zoom_keeps_the_verified_visible_digits(self):
        self.prepare_partial_capture()
        _, detail_box = reframe(self.pose, self.marker, 10)
        first = ViewAssessment(state="blurred", surface="gate", opening=None, plaque=self.marker,
                               number=None, street_marking=None, cue="gatepost")
        second = first.model_copy(update={"state": "legible", "number": "28", "plaque": detail_box})
        zoom = CameraAction(kind="native", region=self.marker, station=None, fov=10)
        done = CameraAction(kind="finish_surface", region=None, station=None, fov=None)
        self.provider.choose_survey_action.side_effect = [(first, zoom), (second, done)]
        self.provider.blind_read.side_effect = [
            ({"number": None, "visiblePrefix": "29"}, b"previous crop"),
            ({"number": "28"}, b"different reading"),
        ]
        self.provider.read_mounted_marker.side_effect = [
            self.provider.read_mounted_marker.return_value,
            {"literal": "28", "streetMarking": None, "mount": "gatepost", "surface": "gate", "box": detail_box},
        ]
        with patch.object(HouseInspection, "options", return_value=[]), patch(
                "house_survey_reverse.row_stations", return_value=[]):
            for _ in range(5):
                self.inspection().step()
        home, = self.store.snapshot(self.run)["houses"]
        self.assertEqual(home["effective"]["visiblePrefix"], "29")
        self.assertEqual(home["shots"][-1]["reading"]["reason"], "conflicting_reads")
        self.assertIsNone(home["effective"]["plate"])

    def test_same_plaque_from_a_new_station_replaces_partial_with_full_literal(self):
        alternate = self.prepare_partial_capture()
        marker = [435, 385, 575, 435]
        self.provider.inspect_reverse_frames.return_value = {"box": marker, "mount": "gatepost", "surface": "gate"}
        self.provider.blind_read.side_effect = [
            ({"number": None, "visiblePrefix": "29"}, b"partly blocked"),
            ({"number": "29A", "visiblePrefix": None}, b"complete address"),
        ]
        self.provider.read_mounted_marker.side_effect = [
            self.provider.read_mounted_marker.return_value,
            {"literal": "29A", "mount": "gatepost", "surface": "gate", "box": marker},
        ]
        with patch.object(HouseInspection, "options", return_value=[self.pose, alternate]):
            for _ in range(4):
                self.inspection().step()
        home, = self.store.snapshot(self.run)["houses"]
        self.assertEqual(home["effective"]["plate"], "29A")
        self.assertNotIn("visiblePrefix", home["effective"])
        self.assertEqual(home["result"]["referenceAttempt"], 2)

    def test_partial_result_is_not_exposed_when_ownership_is_uncertain(self):
        self.provider.blind_read.return_value = ({"number": None, "visiblePrefix": "29"}, b"candidate crop")
        self.provider.read_mounted_marker.return_value = {
            "literal": None, "visiblePrefix": "29", "mount": "gatepost", "surface": "gate", "box": self.marker}
        self.provider.verify_plate_house.return_value = {"sameHouse": False, "surface": "gate"}
        registration = registered_gatepost(self.target, self.pose, self.marker)
        check, _ = read_suspect_marker(self.store, self.provider, b"wide", self.marker, registration, self.pose)
        self.assertEqual(check["reason"], "wrong_house")
        self.assertNotIn("visiblePrefix", check)

    def test_manual_zoom_archives_actual_native_frame_and_trains_reusable_guidance(self):
        self.store.save_reading(self.run, self.owner, self.house, 1, self.candidate)
        self.store.finish_reading(self.run, self.owner, self.house,
                                  {"reason": "wrong_house", "plate": None, "attempt": 1}, None)
        self.store.finish_predictions(self.run, self.owner, {})
        self.store.release(self.run, self.owner, done=True)
        _, native_marker = reframe(self.pose, self.marker, 10)
        self.provider.blind_read.side_effect = [
            ({"number": "17/34", "streetMarking": None}, b"wide crop"),
            ({"number": "17/J4", "streetMarking": None}, b"optical crop"),
            ({"number": "17", "streetMarking": "J4"}, b"optical crop check"),
        ]
        self.provider.inspect_reverse_frames.return_value = {
            "box": native_marker, "surface": "gate", "mount": "gatepost"}
        self.provider.native_frame.return_value = ("jpg", b"optical original")
        service = SurveyService(self.store, lambda _source: lambda _dispatch: self.provider)
        snapshot = service.zoom_plate(self.run, self.house, 1)
        house = snapshot["houses"][0]
        photo = house["shots"][0]
        zoom = photo["reading"]["zoom"]
        self.assertEqual((house["effective"]["plate"], zoom["streetMarking"]), ("17", "J4"))
        self.assertEqual(self.store.photo(self.run, photo["filename"]), b"wide")
        self.assertIn("/frontage/", zoom["detailUrl"])
        self.assertEqual(self.store.frontage_photo(self.run, zoom["detail"]["sha256"]), b"optical original")
        self.assertEqual(house["cameraReflectionStatus"], "pending")
        self.provider.reflect_capture.return_value = {"mount": "gatepost", "ownership": "gate_continuity", "technique": "zoom",
                                                       "obstruction": "distant", "usable": True}
        self.assertTrue(reflect_one(self.store, lambda _: lambda dispatch: self.provider, run=self.run))
        self.assertEqual(self.provider.reflect_capture.call_args.args[2:], (b"optical original", b"optical crop", b"wide"))
        other = outline(2, 0)
        new_run = self.store.create("a-new-survey-0123", "google", self.area, self.start, plan=([other], [], []))
        guidance = camera_guidance(self.store, new_run, other["id"], "gate")
        self.assertTrue(guidance)
        self.assertEqual(guidance[0]["method"], "zoom")
        self.assertNotIn("17", guidance[0]["cue"])

    def test_a_readable_neighbor_crop_stays_a_candidate(self):
        self.provider.blind_read.return_value = ({"number": "29"}, b"crop")
        self.provider.read_mounted_marker.return_value = {
            "literal": "29", "surface": "gate", "mount": "gatepost", "box": self.marker}
        check, crop = read_suspect_marker(self.store, self.provider, b"wide", self.marker, None, self.pose)
        self.assertEqual((check["reason"], check["literal"], check["candidate"], crop), ("wrong_house", None, "29", b"crop"))
        self.provider.verify_plate_house.assert_not_called()
