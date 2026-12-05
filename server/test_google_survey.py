import json
import math
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image
from shapely.geometry import MultiLineString, Point, box

from google_selection_reader import demo_slash_suggestion, focused_ocr, ocr_plates, plate_number, read_plate_closeup, read_selection_view, read_zoomed_plate, recovery_pose, vision_reading
from google_selection_scan import photograph, scan_selection
from google_survey_capture import SurveyPause, image_ray, make_pose, pose_id, ray_pixel, read_door_frame
from google_survey_jobs import captured_photos, learned_camera_angles, pilots, plan_segments, review_pilot, snapshot, step_area, step_street, street_spec, validate_pilots, work_loop
from google_survey_report import as_result
from google_survey_scan import inspect_street_view, partial_parts, read_row, search_distances
from house_number_vision import VisionError, ask_vision, count_vision_dispatches
from map_address_registry import list_map_addresses, save_map_entrance
from street_review import register_batch, review_url
from street_survey import PILOT_STREET, azimuth, summary, verify_number
from survey_ledger import Ledger

def xy(point):
    return {"lng":point.x,"lat":point.y}


class GoogleSurveyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.db = self.path / "house.sqlite3"
        self.store = Ledger(self.path/"work.sqlite3",self.db)

    def test_wide_vision_literal_needs_an_independent_crop_on_the_same_marker(self):
        pose = make_pose({"pano": "test", "point": {"lng": 30, "lat": 0}}, 0, -6.5, 58)
        reply = {"text": "32", "surface": "pillar", "box": [440, 490, 520, 535],
                 "gateBox": None, "doorBox": None, "hintIndex": None}
        with (Image.new("RGB", (640, 640)) as photo, patch("google_selection_reader.ask_vision", return_value=reply),
              patch("google_selection_reader.focused_ocr", return_value=None),
              patch("google_selection_reader.reread_crop") as crop):
            for literal, bounds, success in [("32", [400,480,600,520], True), ("37", [400,480,600,520], False),
                                             ("32", [3,5,100,120], False), (None, None, False)]:
                crop.return_value = {"surface": "pillar", "box": bounds, "text": literal}
                read = vision_reading((photo, "wide"), pose, "Jalan Test 4", [], "test")
                self.assertEqual(bool(read["marks"]), success)
                if success:
                    self.assertEqual((read["reader"], read["unassignedPlate"]["literal"]), ("openai", "32"))
                self.assertEqual(len(crop.call_args.args), 3)

    def test_printed_street_code_can_use_a_documented_map_alias(self):
        self.assertEqual(plate_number("18/J6", "Jalan Desa Temiang 11"), ("18", True))
        self.assertEqual(plate_number("18/6", "Jalan Desa Temiang 11"), ("18", False))
        self.assertIsNone(plate_number("18/J6", "Jalan Desa Temiang 4"))

    def test_camera_history_transfers_outcomes_and_applies_the_latest_feedback(self):
        spec = {"kind": "selection", "doorRevision": 17, "street": "Training Street"}
        job = self.store.submit(spec)
        shots = {}
        route = SimpleNamespace(road=MultiLineString([[(0, 0), (100, 0)]]),
                                point=lambda entry: Point(entry["point"]["lng"], entry["point"]["lat"]))
        for i in range(6):
            pose = make_pose({"pano": str(i), "point": {"lng": 40 + (i >= 3) * 15, "lat": 0}}, 0, -6, 48)
            shots[str(i)] = {"id": i, "mode": "first", "viewRole": "wide", "doorVisible": True,
                             "aim": {"lng": 40, "lat": 8}, "pose": pose,
                             "read": {"digest": "frame-" + str(i), "marks": [{"literal": "24"}] if i < 3 else []}}
        with self.store.write() as db:
            db.execute("INSERT INTO segments(job,seq,span,work) VALUES(?,0,'{}',?)",
                       (job, json.dumps({"shots": shots})))
        with patch("google_survey_jobs.road_for", return_value=route):
            self.assertEqual(learned_camera_angles(self.store, spec["street"]), {})
            initial = learned_camera_angles(self.store, "Another Street")
            self.assertGreater(initial["frontal"], initial["side"])
            for photo in captured_photos(self.store, job, records=[])[0]:
                action = "unreadable" if photo["readings"] else "missed"
                self.store.save_photo_feedback(job, photo["id"], None, action, None if action == "unreadable" else "18", "")
            updated = learned_camera_angles(self.store, "Another Street")
            self.assertGreater(updated["side"], updated["frontal"])

    def test_angle_history_learns_reviewed_retakes_only_at_the_same_frontage(self):
        street = "Training Street"
        job = self.store.submit({"kind": "selection", "street": street, "doorRevision": 17})
        route = SimpleNamespace(road=MultiLineString([[(0, 0), (100, 0)]]),
                                point=lambda item: Point(item["point"]["lng"], item["point"]["lat"]))
        shots = {}
        for i in range(6):
            pose = make_pose({"pano": str(i), "point": {"lng": 40 if i < 3 else 55, "lat": 0}}, 0, -6, 48)
            shots[str(i)] = {"id": i, "mode": "first", "viewRole": "wide", "doorVisible": True,
                             "aim": {"lng": 40, "lat": 8}, "pose": pose, "read": {"digest": str(i), "marks": []}}
        with self.store.write() as db:
            db.execute("INSERT INTO segments(job,seq,span,work) VALUES(?,0,'{}',?)",
                       (job, json.dumps({"shots": shots})))
        photos, refs = captured_photos(self.store, job, records=[])
        base = photos[0]["id"]
        pose = refs[base]["pose"]
        mark = {"box": [315, 298, 325, 323], "literal": "24"}
        seen = {"marks": [mark], "reader": "ocr"}
        def retake(parent, camera, digest, reading=seen):
            return self.store.save_photo_retake(job, parent, camera, digest, reading)
        aligned = retake(base, {**pose, "fov": 30}, "aligned")
        away = retake(base, {**pose, "heading": 40, "fov": 30}, "neighbor")
        step = retake(base, {**pose, "pano": "other"}, "move", {"state": "step_preview", "marks": []})
        moved = retake(step, {**pose, "pano": "other"}, "moved-retake")
        with patch("google_survey_jobs.road_for", return_value=route):
            baseline = learned_camera_angles(self.store, "New Street")
            self.assertEqual(baseline, {"frontal": 0, "side": 0})
            self.store.save_photo_feedback(job, away, None, "correct", "24", "")
            self.store.save_photo_feedback(job, moved, None, "missed", "24", "")
            rec = self.store.save_photo_feedback(job, aligned, None, "angle", None, "", pose)
            self.assertEqual(learned_camera_angles(self.store, "New Street"), baseline)
            rec = self.store.save_photo_feedback(job, aligned, rec["revision"], "correct", "24", "")
            history = learned_camera_angles(self.store, "New Street")
            self.assertGreater(history["frontal"], history["side"])
            self.store.save_photo_feedback(job, aligned, rec["revision"], "unreadable", None, "")
            self.assertEqual(learned_camera_angles(self.store, "New Street"), baseline)
            correction = retake(base, {**pose, "fov": 22}, "manual-correction", {"marks": []})
            self.store.save_photo_feedback(job, correction, None, "missed", "28", "")
            self.assertEqual(learned_camera_angles(self.store, "New Street"), history)

    def test_selection_ocr_hit_skips_openai(self):
        pose = make_pose({"pano": "first", "point": {"lng": 30, "lat": 0}}, 0, -6.5, 48)
        with (Image.new("RGB", (640, 640)) as photo,
              patch("google_selection_reader.door_outline", return_value=None),
              patch("google_selection_reader.ocr_plates", return_value=(("24/2", (295, 365, 320, 380)), [])),
              patch("google_selection_reader.vision_reading") as vision):
            client = SimpleNamespace(image=Mock(return_value=(photo, "first-frame")))
            actual, read = read_selection_view(client, pose, "Jalan Desa Temiang 2", "fixture")
        vision.assert_not_called()
        client.image.assert_called_once_with(pose)
        self.assertEqual(actual, pose)
        self.assertEqual(read["reader"], "ocr")
        self.assertEqual(read["marks"][0]["literal"], "24/J2")
        self.assertEqual(read["marks"][0]["rawLiteral"], "24/2")
        self.assertEqual(read["unassignedPlate"]["contextDigest"], "first-frame")
        self.assertIsNone(plate_number("24/2", "Jalan Desa Temiang 1"))

    def test_wide_ocr_evidence_survives_optional_ownership_service_failure(self):
        pose = make_pose({"pano": "test", "point": {"lng": 30, "lat": 0}}, 0, -6.5, 48)
        action = {"id": 0, "mode": "first", "aim": {"lng": 30, "lat": 8}, "pose": pose}
        state = {"shots": {}}
        with (Image.new("RGB", (640, 640)) as image, patch.dict(os.environ, OPENAI_API_KEY="fixture"),
              patch("google_selection_reader.door_outline", return_value=None),
              patch("google_selection_reader.ocr_plates", return_value=(("42", (305, 300, 333, 323)), [])),
              patch("google_selection_reader.vision_reading", side_effect=VisionError("unavailable")) as vision):
            client = SimpleNamespace(image=Mock(return_value=(image, "original-digest")))
            photograph(SimpleNamespace(street="Jalan Test 3"), None, None, action, client, lambda _: None, state,
                       door_ocr=True, wide_first=True, verify_context=True, frontages=object())
        read = state["shots"][pose_id(pose)]["read"]
        self.assertEqual((read["state"], read["reader"], read["digest"]), ("partial", "ocr", "original-digest"))
        self.assertEqual((read["marks"][0]["literal"], read["unassignedPlate"]["literal"]), ("42", "42"))
        self.assertIsNone(read["marks"][0]["gate"])
        vision.assert_called_once()

    def test_resume_optional_detail_uses_saved_wide_recognition_and_digest(self):
        area = box(0, 0, 50, 20)
        pose = make_pose({"pano": "test", "point": {"lng": 30, "lat": 0}}, 0, -6.5, 48)
        action = {"id": 0, "mode": "first", "side": 1, "aim": {"lng": 30, "lat": 8}, "pose": pose}
        spec = {"polygon": area.__geo_interface__, "doorRevision": 17}
        route = SimpleNamespace(street="Jalan Test 3", project=lambda x, y: (x, y))
        wide_read = {"state": "inspected", "marks": [], "focus": [], "gates": [], "digest": "wide",
                     "door": [270, 210, 345, 420]}
        detail_read = {**wide_read, "digest": "detail", "door": None}
        for repeated_digest in ("wide", "new-wide"):
            with (self.subTest(digest=repeated_digest), Image.new("RGB", (640, 640)) as image,
                  patch("google_selection_reader.door_outline", return_value=None),
                  patch("google_selection_reader.ocr_plates", return_value=(None, [])),
                  patch("google_selection_reader.vision_reading", side_effect=[dict(wide_read), dict(detail_read)]) as vision):
                state = {"initialized": True, "targets": [action], "shots": {}}
                committed = []
                checkpoint = lambda: committed.append(json.dumps(state))
                client = SimpleNamespace(image=Mock(side_effect=[
                    (image, "wide"), SurveyPause("google_unavailable"), (image, repeated_digest), (image, "detail"),
                ]))
                with self.assertRaises(SurveyPause):
                    scan_selection(route, spec, [0, 0, 50], state, client, lambda _: None, checkpoint, refine=False)
                state = json.loads(committed[-1])
                self.assertTrue(state["shots"][pose_id(pose)]["detailPending"])
                scan_selection(route, spec, [0, 0, 50], state, client, lambda _: None, checkpoint, refine=False)
                wide, *details = list(state["shots"].values())
                self.assertTrue(state["firstPassDone"])
                self.assertNotIn("detailPending", wide)
                self.assertEqual(wide["read"]["digest"], "wide")
                if repeated_digest == "wide":
                    self.assertEqual([d["read"]["digest"] for d in details], ["detail"])
                    self.assertEqual([call.args[0][1] for call in vision.call_args_list], ["wide", "detail"])
                else:
                    self.assertEqual(details, [])
                    self.assertEqual(wide["read"]["detailState"], "imagery_changed")
                    vision.assert_called_once()
    def test_new_capture_rule_never_zooms_a_gate_without_an_inner_door(self):
        pose = make_pose({"pano": "first", "point": {"lng": 30, "lat": 0}}, 0, -6.5, 48)
        wide_read = {"state": "inspected", "marks": [], "focus": [{"box": [280, 300, 320, 325]}],
                     "gates": [[200, 400, 800, 900]], "door": None, "digest": "wide"}
        seen = []
        with (Image.new("RGB", (640, 640)) as image,
              patch("google_selection_reader.door_outline", return_value=[258, 210, 329, 407]),
              patch("google_selection_reader.doorway_pose", return_value=pose),
              patch("google_selection_reader.ocr_plates", return_value=(None, [])),
              patch("google_selection_reader.vision_reading", return_value=wide_read)):
            client = SimpleNamespace(image=Mock(return_value=(image, "wide")))
            actual, result = read_selection_view(client, pose, "Jalan Desa Temiang 3", "fixture",
                                                 on_wide=lambda p, r: seen.append((p, r)), wide_first=True)
        self.assertEqual(actual, pose)
        self.assertIs(result, wide_read)
        self.assertEqual(seen, [(pose, wide_read)])
        client.image.assert_called_once_with(pose)

    def test_new_capture_rule_saves_wide_before_one_optional_detail(self):
        pose = make_pose({"pano": "first", "point": {"lng": 30, "lat": 0}}, 0, -6.5, 48)
        wide_read = {"state": "inspected", "marks": [], "focus": [], "gates": [],
                     "door": [270, 210, 345, 420], "digest": "wide"}
        detail_read = {"state": "inspected", "marks": [], "focus": [], "gates": [],
                       "door": [280, 190, 360, 440], "digest": "detail"}
        seen = []
        with (Image.new("RGB", (640, 640)) as image,
              patch("google_selection_reader.door_outline", return_value=None),
              patch("google_selection_reader.doorway_pose", return_value=pose),
              patch("google_selection_reader.ocr_plates", return_value=(None, [])),
              patch("google_selection_reader.vision_reading", side_effect=[wide_read, detail_read])):
            client = SimpleNamespace(image=Mock(side_effect=[(image, "wide"), (image, "detail")]))
            actual, result = read_selection_view(client, pose, "Jalan Desa Temiang 3", "fixture",
                                                 on_wide=lambda p, r: seen.append((p, r)), wide_first=True)
        self.assertEqual(client.image.call_count, 2)
        self.assertEqual(seen, [(pose, wide_read)])
        self.assertEqual(actual["fov"], 34)
        self.assertIs(result, detail_read)
        self.assertEqual(result["firstPose"], pose)

    def test_new_capture_rule_persists_wide_and_detail_as_separate_photos(self):
        pose = make_pose({"pano": "first", "point": {"lng": 30, "lat": 0}}, 0, -6.5, 48)
        detail = make_pose(pose, 2, -7, 20)
        wide_read = {"state": "inspected", "marks": [], "focus": [], "gates": [],
                     "door": [270, 210, 345, 420], "digest": "wide"}
        detail_read = {"state": "inspected", "marks": [], "focus": [], "gates": [],
                       "door": None, "digest": "detail"}
        action = {"id": 0, "side": 1, "aim": {"lng": 30, "lat": 8}, "mode": "first", "pose": pose}
        state = {"shots": {}}

        def inspect(client, original, street, key, *, on_wide, wide_first):
            self.assertTrue(wide_first)
            on_wide(original, wide_read)
            return detail, detail_read

        with patch("google_selection_scan.read_selection_view", side_effect=inspect):
            photograph(SimpleNamespace(street="Jalan Desa Temiang 3"), None, None, action, None,
                       lambda _: None, state, door_ocr=True, wide_first=True, frontages=object())
        shots = list(state["shots"].values())
        self.assertEqual([(s["mode"], s["viewRole"], s["pose"]["fov"])
                          for s in shots], [("first", "wide", 48), ("detail", "detail", 20)])
        self.assertTrue(shots[0]["doorVisible"])

    def test_demo_slash_suggestion_only_matches_the_known_street_code(self):
        self.assertEqual(demo_slash_suggestion("23/12", "Jalan Test 2"), "23/J2")
        self.assertEqual(demo_slash_suggestion("23/2", "Jalan 2"), "23/J2")
        self.assertEqual(demo_slash_suggestion("23A/12", "Jalan Test 12"), "23A/J12")
        self.assertIsNone(demo_slash_suggestion("23/13", "Jalan Test 2"))
        self.assertIsNone(demo_slash_suggestion("23/2", "Jalan Test"))
        self.assertIsNone(demo_slash_suggestion("23/J2", "Jalan Test 2"))

    def test_selection_reads_printed_address_prefixes_without_accepting_street_signs(self):
        street = "Jalan Desa Temiang 3"
        for text, number in (("No. 6", "6"), ("NO.10,JLN.3.TMN\nDESA TEMIANG", "10"),
                             ("No. 10A, Jln Desa Temiang 3", "10A")):
            with self.subTest(text=text):
                self.assertEqual(plate_number(text, street), (number, False))
        for text in ("NO.10,JLN.4.TMN DESA TEMIANG", "NO.10,JLN.3.TMN DESA JAYA", "NO.10,JLN.3",
                     "NO. RUMAH: 2 - 68", "JALAN DESA TEMIANG 3\nNO. RUMAH: 2 - 68\n70200 SEREMBAN",
                     "NO. 6 / 8", "NO. 6 JLN DESA TEMIANG 3 / 8", "NO. 10B CAR WASH"):
            with self.subTest(text=text):
                self.assertIsNone(plate_number(text, street))

    def test_selection_closeup_keeps_a_complete_number_with_printed_address_text(self):
        pose = make_pose({"pano": "first", "point": {"lng": 20, "lat": 0}}, 0, -6.5, 24)
        text = "NO.10,JLN.3.TMN\nDESA TEMIANG"
        reply = {"text": text, "surface": "plaque", "box": [428, 481, 575, 516],
                 "plaqueBox": [413, 479, 588, 520], "visibility": "obscured", "inscriptionComplete": True}
        with (Image.new("RGB", (640, 640)) as photo,
              patch("google_selection_reader.focused_ocr", return_value=None),
              patch("google_selection_reader.ocr_plates", return_value=(None, [])),
              patch("google_selection_reader.find_closeup_plate", return_value=None),
              patch("google_selection_reader.ask_vision", return_value=reply)):
            reading = read_zoomed_plate((photo, "detail"), pose, "Jalan Desa Temiang 3", (260, 300, 380, 340), photo, "fixture")
        self.assertEqual(reading["detail"]["reason"], "read")
        self.assertEqual(reading["detail"]["rawText"], text)
        mark, = reading["marks"]
        self.assertEqual((mark["number"], mark["literal"]), ("10", "10"))
        self.assertIsNone(mark["gate"])

    def test_completed_selection_recovers_missed_numbers_from_saved_transcriptions(self):
        from shapely.geometry import mapping

        area = box(3, 4, 38, 13)
        road = MultiLineString([[(0, 0), (50, 0)]])
        route = SimpleNamespace(street="Jalan Desa Temiang 3", road=road, project=lambda x, y: (x, y),
                                coordinate=xy, point=lambda shot: Point(shot["point"]["lng"], shot["point"]["lat"]))
        spec = {"kind": "selection", "street": route.street, "polygon": mapping(area), "doorFirst": True}
        job = self.store.submit(spec)
        report = {"street": route.street, "doors": [], "counts": {"read": 0, "pending": 0, "newVerified": 0}}
        result = json.dumps({"sourceEngine": "google_survey", "status": "needs_evidence", "entrances": [], "report": report})
        shots = {}
        for east, text in [(10, "No. 6"), (20, "NO.10,JLN.3.TMN\nDESA TEMIANG"), (30, "NO. RUMAH: 2 - 68"), (48, "No. 52")]:
            name = f"camera-{east}"
            shots[name] = {
                "pose": make_pose({"pano": name, "point": {"lng": east, "lat": 0}}, 0, -6.5, 24),
                "aim": {"lng": east, "lat": 8}, "mode": "first",
                "read": {"state": "inspected", "marks": [], "digest": name, "reader": "openai",
                         "detail": {"rawText": text, "reason": "format_rejected", "inscription": [300, 200, 340, 220]}},
            }
        with self.store.write() as db:
            db.execute("UPDATE jobs SET state='complete',result=? WHERE id=?", (result, job))
            db.execute("INSERT INTO segments(job,seq,span,work) VALUES(?,0,?,?)",
                       (job, json.dumps({"span": [0, 0, 50]}), json.dumps({"shots": shots})))
        with patch("google_survey_jobs.road_for", return_value=route):
            current = snapshot(self.store, job)["result"]
        self.assertEqual([(row["literal"], row["status"], row["cameras"]) for row in current["report"]["doors"]],
                         [("6", "read", 1), ("10", "read", 1)])
        self.assertEqual(current["report"]["counts"], {"read": 2, "pending": 2, "newVerified": 0})
        self.assertTrue(all("point" not in row and area.covers(Point(*row["displayPoint"].values()))
                            for row in current["report"]["doors"]))
        self.assertEqual(current["entrances"], [])
        self.assertEqual(self.store.get(job)["result"], result)
        self.assertEqual(self.store.stats(job)[0], {})

    def test_selection_photo_review_links_follow_only_earlier_runs_of_that_selection(self):
        spec = {"kind": "selection", "street": "Jalan Test 3"}
        item = {"number": 1, "lat": 2.76, "lng": 101.93, "heading": 180, "fov": 48}
        first = self.store.submit(spec)
        other = self.store.submit({**spec, "polygon": {"type": "Polygon", "coordinates": []}})
        retry = self.store.submit({**spec, "selectionKey": first, "retryFrom": first})
        later = self.store.submit({**spec, "selectionKey": first, "retryFrom": retry})
        for job in (first, other, later):
            register_batch(self.db, job, spec["street"], [item])
        with self.store.write() as db:
            db.execute("UPDATE jobs SET state='paused' WHERE id=?", (retry,))
        expected = {"batch": first, "href": review_url(first), "photoCount": 1}
        self.assertEqual(snapshot(self.store, retry)["result"]["photoReviews"], [expected])
        self.assertEqual(self.store.stats(retry)[0], {})

        register_batch(self.db, retry, spec["street"], [item, {**item, "number": 2}])
        stored = json.dumps({"status": "needs_evidence", "entrances": []})
        with self.store.write() as db:
            db.execute("UPDATE jobs SET state='complete',result=? WHERE id=?", (stored, retry))
        self.assertEqual(snapshot(self.store, retry)["result"]["photoReviews"], [
            {"batch": retry, "href": review_url(retry), "photoCount": 2}, expected,
        ])
        self.assertEqual(self.store.get(retry)["result"], stored)

    def test_selection_keeps_a_legible_unassigned_plate_only_within_the_drawn_frontage(self):
        road = MultiLineString([[(0, 0), (50, 0)]])
        route = SimpleNamespace(street="Jalan Desa Temiang 3", road=road, coordinate=xy,
                                point=lambda shot: Point(shot["point"]["lng"], shot["point"]["lat"]))
        for heading, expected in [(0, ["6"]), (180, [])]:
            with self.subTest(heading=heading):
                pose = make_pose({"pano": "first", "point": {"lng": 20, "lat": 0}}, heading, -6.5, 24)
                action = {"pose": pose, "aim": {"lng": 20, "lat": 8}, "candidateId": "candidate"}
                read = {"marks": [], "gates": [], "focus": [], "digest": "fixed", "reader": "openai",
                        "unassignedPlate": {"literal": "No. 6", "box": [300, 200, 340, 220]}}
                state = {"shots": {}}
                with patch("google_selection_scan.read_selection_view", return_value=(pose, read)):
                    photograph(route, [0, 0, 50], box(3, 4, 38, 13), action, None, None, state, door_ocr=True)
                shot, = state["shots"].values()
                self.assertEqual([mark["literal"] for mark in shot["read"]["marks"]], expected)
                for mark in shot["read"]["marks"]:
                    self.assertIsNone(mark["gate"])
                    self.assertNotIn("candidateId", mark)

    def test_plate_crop_keeps_color_when_gray_is_weak_and_rejects_a_confident_conflict(self):
        bounds = (290, 302, 352, 333)
        with Image.new("RGB", (640, 640)) as photo:
            with patch("google_selection_reader.recognize_line_with_score",
                       side_effect=[("31", .94), ("81", .73), ("31", .91)]):
                self.assertEqual(focused_ocr(photo, bounds, "Jalan Test 2"), ("31", bounds))
            with patch("google_selection_reader.recognize_line_with_score", side_effect=[("31", .94), ("81", .91)]):
                self.assertIsNone(focused_ocr(photo, bounds, "Jalan Test 2"))

    def test_faded_suffix_is_read_verbatim_when_two_color_channels_agree(self):
        bounds = (289, 303, 338, 329)
        with (Image.new("RGB", (640, 640)) as photo,
              patch("google_selection_reader.recognize_line_with_score",
                    side_effect=[("31/12", .94)] * 4 + [("31/J2", .90), ("31/J2", .96), ("31/12", .94)])):
            self.assertEqual(focused_ocr(photo, bounds, "Jalan Test 2", inscription=True), ("31/J2", bounds))

    def test_complete_coded_read_survives_a_separator_lost_in_the_first_crop(self):
        bounds = (289, 303, 338, 329)
        with (Image.new("RGB", (640, 640)) as photo,
              patch("google_selection_reader.recognize_line_with_score",
                    side_effect=[("3102", .95), ("3102", .90), ("31/J2", .81),
                                 ("31/12", .90), ("31/J2", .88), ("31/J2", .87)])):
            self.assertEqual(focused_ocr(photo, bounds, "Jalan Test 2", inscription=True), ("31/J2", bounds))

    def test_frontage_ocr_keeps_a_reading_near_the_upper_gate_rail(self):
        with Image.new("RGB", (640, 640), "black") as photo:
            photo.paste("white", (278, 240, 300, 261))

            def detect(image):
                bounds = image.getbbox()
                if image.width <= photo.width or not bounds:
                    return []
                left, top, right, bottom = bounds
                return [("31", .96, [(left, top), (right, top), (right, bottom), (left, bottom)])]

            with (patch("google_selection_reader.detected_lines", side_effect=detect),
                  patch("google_selection_reader.read_line", return_value=None)):
                accepted, hints = ocr_plates(photo, "Jalan Test 2")
        self.assertIsNone(accepted)
        self.assertEqual(len(hints), 1)
        self.assertAlmostEqual(hints[0][1], 240, delta=3)

    def test_owned_gate_hint_uses_detector_pixels_and_conflicting_text_triggers_closeup(self):
        pose = make_pose({"pano": "first", "point": {"lng": 30, "lat": 0}}, 170, -6.5, 48)
        hint = (278, 235, 302, 248)
        reply = {"text": None, "surface": "gate", "box": [470, 390, 520, 450],
                 "gateBox": [300, 330, 700, 610], "doorBox": None, "hintIndex": 0}
        with (Image.new("RGB", (640, 640)) as photo,
              patch("google_selection_reader.ask_vision", side_effect=[reply, {**reply, "text": "81"}]),
              patch("google_selection_reader.focused_ocr", return_value=("31", hint)) as recognize):
            frame = (photo, "wide")
            stable = vision_reading(frame, pose, "Jalan Test 2", [hint], "fixture")
            conflict = vision_reading(frame, pose, "Jalan Test 2", [hint], "fixture")
            recognize.assert_called_with(photo, hint, "Jalan Test 2")
        self.assertEqual(stable["marks"][0]["literal"], "31")
        self.assertEqual(stable["marks"][0]["gate"]["digest"], "wide")
        self.assertEqual(conflict["marks"], [])
        self.assertEqual(conflict["focus"][0]["box"], list(hint))

    def test_stable_plate_crop_skips_full_scan_and_vision(self):
        pose = make_pose({"pano": "first", "point": {"lng": 30, "lat": 0}}, 170, -6.5, 10)
        bounds = (290, 302, 352, 333)
        with (Image.new("RGB", (640, 640)) as photo,
              patch("google_selection_reader.recognize_line_with_score", side_effect=[("31/J2", .93), ("31/J2", .88)]),
              patch("google_selection_reader.ocr_plates") as full_scan,
              patch("google_selection_reader.ask_vision") as vision):
            read = read_zoomed_plate((photo, "frame"), pose, "Jalan Test 2", bounds, photo, "fixture")
        self.assertEqual(read["marks"][0]["literal"], "31/J2")
        self.assertEqual(read["cropStage"], "before_vision")
        full_scan.assert_not_called()
        vision.assert_not_called()

    def test_selection_retries_at_tighter_fov_and_ocr_still_goes_first(self):
        pose = make_pose({"pano": "first", "point": {"lng": 30, "lat": 0}}, 0, -6.5, 48)
        reply = {"text": None, "surface": "plaque", "box": [490, 540, 535, 565],
                 "gateBox": None, "doorBox": [425, 300, 560, 630]}
        hit = ("24", (299, 307, 320, 329))
        with (Image.new("RGB", (640, 640)) as photo,
              patch("google_selection_reader.door_outline", return_value=None),
              patch("google_selection_reader.ocr_plates", side_effect=[(None, []), (hit, [])]),
              patch("google_selection_reader.ask_vision", return_value=reply) as vision):
            client = SimpleNamespace(image=Mock(side_effect=[(photo, "wide"), (photo, "detail")]))
            actual, read = read_selection_view(client, pose, "Jalan Desa Temiang 2", "fixture")
        self.assertEqual([call.args[0]["fov"] for call in client.image.call_args_list], [48, 10])
        self.assertEqual((actual["pano"], actual["point"]), (pose["pano"], pose["point"]))
        self.assertEqual(read["firstPose"], pose)
        self.assertEqual(read["digest"], "detail")
        self.assertEqual(read["marks"][0]["number"], "24")
        self.assertEqual(read["contextDoor"]["digest"], "wide")
        self.assertNotIn("unassignedPlate", read)
        vision.assert_called_once()
        self.assertNotIn("24", vision.call_args.args[4][0]["text"])

    def test_selection_does_not_attach_a_separate_inner_door(self):
        pose = make_pose({"pano": "first", "point": {"lng": 30, "lat": 0}}, 0, -6.5, 48)
        wide = {"text": None, "surface": "plaque", "box": [720, 540, 790, 570],
                "gateBox": None, "doorBox": [390, 300, 480, 630]}
        hit = ("24", (299, 307, 320, 329))
        with (Image.new("RGB", (640, 640)) as photo,
              patch("google_selection_reader.door_outline", return_value=None),
              patch("google_selection_reader.ocr_plates", side_effect=[(None, []), (hit, [])]),
              patch("google_selection_reader.ask_vision", return_value=wide)):
            client = SimpleNamespace(image=Mock(side_effect=[(photo, "wide"), (photo, "detail")]))
            _, read = read_selection_view(client, pose, "Jalan Test 2", "fixture")
        self.assertEqual(read["marks"][0]["literal"], "24")
        self.assertIsNone(read["marks"][0]["gate"])
        self.assertNotIn("contextDoor", read)
        self.assertEqual(read["unassignedPlate"]["literal"], "24")
        self.assertEqual(read["unassignedPlate"]["contextDigest"], "wide")

    def test_selection_does_not_attach_a_targeted_plaque_outside_the_original_gate(self):
        street = "Jalan Desa Temiang 2"
        pose = make_pose({"pano": "first", "point": {"lng": 30, "lat": 0}}, 227.8, -10.1, 26)
        plaque = [628, 425, 718, 490]
        wide = {"text": None, "surface": "plaque", "box": plaque, "gateBox": [10, 445, 610, 800],
                "doorBox": [280, 270, 400, 620]}
        tight = {"text": "22", "surface": "plaque", "box": [464, 455, 540, 555],
                 "plaqueBox": [430, 420, 574, 588], "visibility": "complete", "inscriptionComplete": True}
        unrelated_ocr = (("91", (20, 20, 70, 50)), [])
        with (Image.new("RGB", (640, 640)) as photo,
              patch("google_selection_reader.door_outline", return_value=None),
              patch("google_selection_reader.ocr_plates", side_effect=[(None, []), unrelated_ocr]),
              patch("google_selection_reader.ask_vision", side_effect=[wide, tight]) as vision):
            client = SimpleNamespace(image=Mock(side_effect=[(photo, "wide"), (photo, "detail")]))
            actual, read = read_selection_view(client, pose, street, "fixture")
        self.assertEqual([call.args[2] for call in vision.call_args_list], ["selection_door_and_plate", "zoomed_fixed_plate"])
        self.assertEqual(actual["fov"], 10)
        self.assertAlmostEqual(actual["heading"], image_ray(pose, 430.72, 292.8)[0], delta=.06)
        self.assertFalse(read["detail"]["relocated"])
        self.assertEqual(read["marks"], [])
        self.assertEqual(read["unassignedPlate"]["literal"], "22")
        self.assertEqual(read["unassignedPlate"]["contextDigest"], "wide")
        self.assertNotIn("contextDoor", read)

    def test_selection_reframes_using_the_unreadable_closeups_own_box(self):
        pose = make_pose({"pano": "first", "point": {"lng": 30, "lat": 0}}, 170, -6.5, 48)
        wide = {"text": "89A", "surface": "plaque", "box": [496, 540, 529, 565],
                "gateBox": [360, 410, 680, 840], "doorBox": None}
        off_center = {"text": "24/32", "surface": "plaque", "box": [330, 557, 402, 600],
                      "plaqueBox": [312, 539, 423, 622], "visibility": "complete", "inscriptionComplete": True}
        centered = {"text": "24/J2", "surface": "plaque", "box": [456, 479, 561, 550],
                    "plaqueBox": [415, 450, 590, 588], "visibility": "complete", "inscriptionComplete": True}
        with (Image.new("RGB", (640, 640)) as photo,
              patch("google_selection_reader.door_outline", return_value=None),
              patch("google_selection_reader.ocr_plates", return_value=(None, [])),
              patch("google_selection_reader.blind_crop_read", return_value=None),
              patch("google_selection_reader.ask_vision", side_effect=[wide, off_center, centered])):
            client = SimpleNamespace(image=Mock(side_effect=[(photo, "wide"), (photo, "first"), (photo, "centered")]))
            actual, read = read_selection_view(client, pose, "Jalan Desa Temiang 2", "fixture")
        self.assertEqual(actual["fov"], 10)
        self.assertEqual(read["reframe"]["action"], "recenter")
        self.assertEqual(read["reframe"]["from"]["digest"], "first")
        self.assertEqual(read["reframe"]["from"]["detail"]["reason"], "format_rejected")
        self.assertAlmostEqual(actual["heading"], image_ray(read["reframe"]["from"]["pose"], 235.2, 371.52)[0], delta=.06)
        self.assertEqual(read["marks"][0]["literal"], "24/J2")
        self.assertEqual(read["marks"][0]["gate"]["digest"], "wide")

    def test_selection_recovers_plate_above_old_aim_and_keeps_neighbor_unassigned(self):
        wide_pose = make_pose({"pano": "first", "point": {"lng": 30, "lat": 0}}, 170, -6.5, 48)
        wide_reply = {"text": None, "surface": "pillar", "box": [490, 540, 530, 570],
                      "gateBox": [380, 450, 660, 780], "doorBox": None}
        missing = {"text": None, "surface": "plaque", "box": None, "plaqueBox": None,
                   "visibility": "not_found", "inscriptionComplete": False}
        plate = (290, 63, 330, 98)
        polygon = [(290, 63), (330, 63), (330, 98), (290, 98)]
        with (Image.new("RGB", (640, 640)) as wide, Image.new("RGB", (640, 640)) as tight,
              Image.new("RGB", (640, 640)) as wider,
              patch("google_selection_reader.ocr_plates", return_value=(None, [])),
              patch("google_selection_reader.focused_ocr", side_effect=lambda photo, box, *args, **kwargs:
                    ("21/2", plate) if photo is wider and box == plate else None),
              patch("google_selection_reader.detected_lines", side_effect=lambda photo:
                    [("21/2", .98, polygon)] if photo is wider else []),
              patch("google_selection_reader.ask_vision", side_effect=[wide_reply, missing]) as vision):
            client = SimpleNamespace(image=Mock(side_effect=[(wide, "wide"), (tight, "tight"), (wider, "wider")]))
            final, read = read_selection_view(client, wide_pose, "Jalan Test 2", "fixture")
        self.assertEqual([call.args[0]["fov"] for call in client.image.call_args_list], [48, 10, 16])
        self.assertEqual(final["pano"], wide_pose["pano"])
        self.assertEqual(read["marks"], [])
        self.assertEqual(read["unassignedPlate"]["literal"], "21/2")
        self.assertEqual(read["unassignedPlate"]["box"], list(plate))
        self.assertLess(read["unassignedPlate"]["contextBox"][3], .45 * 640)
        self.assertEqual(read["focus"][0]["reason"], "ownership_unclear")
        self.assertEqual(vision.call_count, 2)

    def test_selection_widens_clipped_plate_but_switches_views_when_obscured(self):
        wide = make_pose({"pano": "first", "point": {"lng": 30, "lat": 0}}, 170, -6.5, 48)
        tight = make_pose(wide, 168.5, -4.5, 10)
        target = (210, 260, 356, 380)
        detail = {"plaque": (550, 301, 640, 430), "inscription": None, "visibility": "clipped", "reason": "clipped"}
        action, adjusted = recovery_pose(tight, wide, target, detail)
        self.assertEqual(action, "widen")
        self.assertGreater(adjusted["fov"], tight["fov"])
        self.assertEqual(recovery_pose(tight, wide, target, {**detail, "visibility": "obscured"}), (None, None))

    def test_selection_reframes_an_obscured_rim_and_abstains_when_vision_disagrees(self):
        wide = make_pose({"pano": "first", "point": {"lng": 30, "lat": 0}}, 170, -6.5, 48)
        tight = make_pose(wide, 170, -6.5, 12)
        first = {"marks": [{"literal": "131"}], "reader": "openai", "digest": "first",
                 "detail": {"visibility": "obscured", "plaque": (270, 300, 430, 422),
                            "inscription": (308, 327, 395, 375)}}
        second = {"marks": [{"literal": "31"}], "reader": "openai", "digest": "second"}
        with (Image.new("RGB", (640, 640)) as photo,
              patch("google_selection_reader.read_zoomed_plate", side_effect=[first, second]) as read):
            client = SimpleNamespace(image=Mock(side_effect=[(photo, "first"), (photo, "second")]))
            final, result = read_plate_closeup(client, tight, wide, (photo, "wide"), "Jalan Test 2",
                                               (301, 310, 349, 340), "fixture")
        self.assertEqual(final["fov"], 10)
        self.assertEqual(result["marks"], [])
        self.assertEqual(result["reframe"]["action"], "recenter_inscription")
        self.assertIsNone(read.call_args.kwargs["inscription"])

    def test_street_survey_uses_adaptive_closeup_and_rechecks_the_literal_and_gate(self):
        wide = make_pose({"pano": "first", "point": {"lng": 30, "lat": 0}}, 170, -6.5, 48)
        tight = make_pose(wide, 168.5, -4.5, 10)
        adjusted = make_pose(tight, 166, -3, 10)
        context = {"pose": wide, "digest": "opening", "plate": [280, 300, 310, 325]}
        action = {"pose": tight, "context": context, "mode": "tight"}
        mark = {"literal": "19/2", "angle": (166, -3), "box": [287, 300, 338, 335], "reader": "openai"}
        with (Image.new("RGB", (640, 640)) as photo,
              patch("google_survey_scan.read_plate_closeup", return_value=(adjusted, {
                  "marks": [mark], "focus": [], "digest": "closeup",
              })) as closeup,
              patch("google_survey_scan.read_focused_plate", return_value={"text": "19/2", "box": mark["box"]}),
              patch("google_survey_scan.restored_owner", return_value=[100, 250, 800, 850])):
            client = SimpleNamespace(image=lambda pose: (photo, "opening" if pose == wide else "closeup"))
            actual, read = inspect_street_view(client, action, "Jalan Test 2")
        closeup.assert_called_once()
        self.assertEqual(actual["pose"], adjusted)
        self.assertEqual(read["marks"][0]["gate"]["pose"], wide)
        self.assertFalse(read["marks"][0]["requireInnerDoor"])

    def test_clear_centered_plate_uses_one_blind_image_call(self):
        pose = make_pose({"pano": "first", "point": {"lng": 30, "lat": 0}}, 0, -5, 50)
        reply = {"text": "24-J2", "surface": "plaque", "box": [371, 530, 393, 550],
                 "gateBox": [398, 310, 602, 791]}
        with (
            Image.new("RGB", (640, 640)) as photo,
            patch.dict(os.environ, {"OPENAI_API_KEY": "fixture"}),
            patch("google_survey_capture.ask_vision", return_value=reply) as vision,
        ):
            calls = []
            read = read_door_frame((photo, "image-1"), pose, "Jalan Desa Temiang 2", lambda: calls.append(1))
        vision.assert_called_once()
        self.assertEqual(calls, [1])
        prompt, frame = vision.call_args.args[4]
        self.assertNotIn("24", prompt["text"])
        self.assertEqual(frame["type"], "input_image")
        self.assertEqual(read["marks"][0]["literal"], "24-J2")
        self.assertFalse(read["focus"])

    def test_readable_plaque_can_be_reported_with_an_incomplete_gate(self):
        pose = make_pose({"pano": "first", "point": {"lng": 30, "lat": 0}}, 0, -5, 50)
        reply = {"text": "24-J2", "surface": "plaque", "box": [371, 530, 393, 550], "gateBox": None}
        with (
            Image.new("RGB", (640, 640)) as photo,
            patch.dict(os.environ, {"OPENAI_API_KEY": "fixture"}),
            patch("google_survey_capture.ask_vision", return_value=reply),
        ):
            read = read_door_frame((photo, "image-1"), pose, "Jalan Desa Temiang 2", lambda: None)
        self.assertEqual(read["marks"][0]["literal"], "24-J2")
        self.assertIsNone(read["marks"][0]["gate"])

    def test_selection_first_pass_exposes_read_before_independent_pair(self):
        from shapely.geometry import mapping

        road = MultiLineString([[(0, 0), (60, 0)]])
        area = box(25, 3, 35, 18)
        route = SimpleNamespace(street="Jalan Desa Temiang 2", road=road, roofs=[], junctions=[],
                                boundary=box(0, -5, 60, 24), neighbors=None, project=lambda x, y: (x, y),
                                coordinate=xy, point=lambda stop: Point(stop["point"]["lng"], stop["point"]["lat"]))
        pose = make_pose({"pano": "first", "point": {"lng": 30, "lat": 0}}, 0, -5, 50)
        target = {"id": 0, "side": 1, "aim": {"lng": 30, "lat": 8}, "mode": "first", "pose": pose}
        state = {"initialized": True, "targets": [target], "stops": {"first": pose}}
        plan = {"polygon": mapping(area)}
        reply = {"text": "24-J2", "surface": "plaque", "box": [371, 530, 393, 550],
                 "gateBox": [398, 310, 602, 791]}
        with (
            Image.new("RGB", (640, 640)) as photo,
            patch.dict(os.environ, {"OPENAI_API_KEY": "fixture"}),
            patch("google_survey_capture.ask_vision", return_value=reply) as vision,
        ):
            client = SimpleNamespace(image=lambda _: (photo, "image-1"))
            scan_selection(route, plan, [0, 20, 40], state, client, lambda _: None, lambda: None, refine=False)
            tasks = [{"result": None, "span": json.dumps({"span": [0, 20, 40]}), "work": json.dumps(state)}]
            door, = partial_parts(route, tasks)[0]["doors"]
            self.assertEqual(door["literal"], "24-J2")
            self.assertEqual(door["status"], "read")
            self.assertEqual(door["displayPoint"], target["aim"])
            self.assertNotIn("point", door)
            part = scan_selection(route, plan, [0, 20, 40], state, client, lambda _: None, lambda: None, refine=True)
        vision.assert_called_once()
        self.assertEqual(part["doors"][0]["status"], "read")
        self.assertFalse(self.db.exists())

    def test_drawn_row_photographs_each_displayed_frontage_once(self):
        from shapely.geometry import mapping

        area = box(1, 2, 36, 22)
        route = SimpleNamespace(street="Jalan Test", road=MultiLineString([[(0, 0), (50, 0)]]),
                                roofs=[], junctions=[], landmarks=[], boundary=area,
                                spans=lambda _: [[0, 0, 50]], project=lambda x, y: (x, y), coordinate=xy,
                                point=lambda shot: Point(shot["point"]["lng"], shot["point"]["lat"]))
        spec = {"kind": "selection", "doorFirst": True, "street": route.street, "polygon": mapping(area)}
        outlines = [{"id": "west", "geometry": mapping(box(2, 4, 9, 18))},
                    {"id": "east", "geometry": mapping(box(25, 6, 34, 19))}]
        selection = {"frontage": {"name": route.street, "status": "matched"}, "footprints": outlines}
        with patch("map_range.satellite_selection", return_value=selection):
            plans = json.loads(json.dumps(plan_segments(route, spec, None)))
            with (patch("survey_households.household_report", side_effect=AssertionError("cold search consulted old evidence")),
                  patch("google_survey_jobs.learned_camera_angles", side_effect=AssertionError("cold search consulted training"))):
                cold_plans = plan_segments(route, {**spec, "cold": True, "doorRevision": 17}, None, self.store)
                self.assertEqual(json.loads(json.dumps(cold_plans)), plans)
        def metadata(location):
            lat, lng = map(float, location.split(","))
            return {"pano": location, "point": {"lat": lat, "lng": lng}}

        targets = []
        for plan in plans:
            state = {}
            with patch("google_selection_scan.photograph"):
                scan_selection(route, {**spec, **plan}, plan["span"], state, SimpleNamespace(metadata=metadata),
                               None, lambda: None, refine=False)
            targets.extend(state["targets"])
        self.assertCountEqual([t["candidateId"] for t in targets], ["west", "east"])
        self.assertCountEqual([(t["aim"]["lng"], t["aim"]["lat"]) for t in targets], [(5.5, 4), (29.5, 6)])

        with patch("map_range.satellite_selection", return_value=None):
            self.assertNotIn("frontageAims", plan_segments(route, spec, None)[0])

    def test_optical_rays_follow_full_frame_when_tilted(self):
        stop = {"pano":"a","point":{"lng":100,"lat":2}}
        for heading,pitch,fov in ((359,12,60),(134,-17,8),(45,-3,90)):
            pose = make_pose(stop,heading,pitch,fov)
            for x,y in ((320,320),(21,270),(598,570)):
                self.assertLess(math.dist(ray_pixel(pose,*image_ray(pose,x,y)),(x,y)),.001)
            self.assertIsNone(ray_pixel(pose,(heading+180)%360,pitch))

    def test_third_distinct_camera_required_when_footprint_is_uncertain(self):
        road = MultiLineString([[(0,0),(60,0)]])
        gate, sign = Point(30,9),Point(29,9)
        def mark(i,x):
            p = Point(x,.1)
            return {"point":p,"pano":str(i),"photoId":str(i),"digest":str(i),"heading":azimuth(p,sign),
                    "gateHeading":azimuth(p,gate),"gateEvidence":{"capture":{}},
                    "physical":True,"coded":False,"literal":"22-J7","number":"22","capture":{}}
        marks = [mark(1,21),mark(2,29),mark(3,38)]
        def verify(rows,match=lambda _:True):
            return verify_number(rows,road,[],lambda x,y:(x,y),xy,box(0,-4,60,20),"Jalan Test 7",None,Event(),None,image_match=match)
        self.assertEqual(verify(marks[:2]),("needs_third_camera",None))
        self.assertIsNone(verify([*marks[:2],{**marks[2],"pano":"1"}])[1])
        self.assertIsNone(verify([*marks[:2],mark(4,21.5)])[1])
        self.assertIsNone(verify(marks,lambda _:False)[1])
        reason,(position,proof,ids)=verify(marks)
        self.assertIsNone(reason)
        self.assertLess(position.distance(gate),.001)
        self.assertEqual(proof["outlineStatus"],"pending")
        self.assertEqual(len(set(ids)),3)

    def test_scoped_physical_openings_locate_the_gate_without_borrowing_a_roof_depth(self):
        road = MultiLineString([[(0, 0), (60, 0)]])
        threshold, plate = Point(30, 8), Point(29, 8)
        observations = []
        for i, x in enumerate((24, 35)):
            camera = Point(x, 0)
            observations.append({"point": camera, "pano": f"p{i}", "photoId": f"r{i}", "digest": f"d{i}",
                                 "heading": azimuth(camera, plate), "gateHeading": azimuth(camera, threshold),
                                 "gateEvidence": {"capture": {}}, "gateRef": {"wholeOpening": True},
                                 "requireInnerDoor": False, "reader": "ocr", "physical": True, "coded": True,
                                 "literal": "18-J1", "number": "18", "capture": {}})

        def verify(rows, match=lambda _: True):
            return verify_number(rows, road, [], lambda x,y:(x,y), xy, box(0, -4, 60, 20),
                                 "Jalan Test 1", [0, 20, 40], Event(), None,
                                 image_match=match, surveyed_openings=True)

        reason, pair = verify(observations)
        self.assertIsNone(reason)
        self.assertLess(pair[0].distance(threshold), .01)
        self.assertIsNone(verify(observations[:1])[1])
        self.assertIsNone(verify([observations[0], {**observations[1], "pano": "p0"}])[1])
        self.assertIsNone(verify(observations, lambda _: False)[1])

    def test_two_ocr_views_need_a_matching_located_inner_door_without_gate_boxes(self):
        road = MultiLineString([[(0, 0), (60, 0)]])
        roof = box(24, 9.5, 36, 19)
        entrance, plate = Point(30, 9), Point(29, 9)

        def observation(index, x):
            camera = Point(x, .1)
            return {"point": camera, "pano": f"p{index}", "photoId": f"r{index}", "digest": f"d{index}",
                    "heading": azimuth(camera, plate), "reader": "ocr", "physical": True, "coded": False,
                    "literal": "24/2", "number": "24", "capture": {}, "gateHeading": None,
                    "innerDoorEvidence": {"capture": {"kind": "door"}, "heading": azimuth(camera, entrance)}}

        first, second = observation(1, 23), observation(2, 37)

        def verify(rows, match):
            return verify_number(rows, road, [roof], lambda x,y:(x,y), xy, box(0, -4, 60, 20),
                                 "Jalan Test 2", None, Event(), None, image_match=match)

        reason, result = verify([first, second], lambda _: True)
        self.assertIsNone(reason)
        self.assertLess(result[0].distance(entrance), .01)
        self.assertEqual(verify([first, {**second, "rawLiteral": "24/12"}], lambda _: True), ("needs_views", None))
        self.assertEqual(verify([first, {**second, "pano":first["pano"]}], lambda _: True), ("needs_views", None))
        different_doors = lambda proof: not any(p["capture"].get("kind") == "door" for p in proof["photos"])
        self.assertEqual(verify([first, second], different_doors), ("needs_same_gate", None))

    def test_global_counts_survive_failure_parallel_jobs_and_isolated_registries(self):
        second=Ledger(self.store.path,self.path/"isolated.sqlite3")
        a=self.store.submit({"kind":"address","street":"a"})
        b=second.submit({"kind":"address","street":"a"})
        _,first,_=self.store.claim()
        _,other,_=second.claim()
        self.assertNotEqual(a,b)
        def take(i):
            try:
                if i%2:
                    self.store.reserve(a,first,"static")
                else:
                    second.reserve(b,other,"metadata")
                return 1
            except SurveyPause:
                return 0
        with patch("survey_ledger.LIMIT",4), ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(take,range(9))),4)
        self.assertEqual(Ledger(self.store.path,self.db).stats(a)[1]["google"],4)
        self.assertEqual(self.store.submit({"kind":"address","street":"a"}),a)
        self.assertEqual(self.store.stats(a)[1]["openai"],0)

    def test_interactive_box_runs_when_campaign_budget_is_exhausted(self):
        campaign = self.store.submit({"kind": "street", "street": PILOT_STREET})
        _, campaign_owner, _ = self.store.claim()
        selection = self.store.submit({"kind": "selection", "street": PILOT_STREET, "doorFirst": True})
        _, selection_owner, _ = self.store.claim()
        with patch("survey_ledger.LIMIT", 1):
            self.store.reserve(campaign, campaign_owner, "vision")
            self.store.check_new_segment(selection, selection_owner)
            self.store.reserve(selection, selection_owner, "vision")
            self.store.reserve(selection, selection_owner, "vision")
            self.assertEqual(self.store.stats(selection), ({"vision": 2}, {"google": 0, "openai": 2, "limit": None}))
            self.assertEqual(self.store.stats(campaign)[1]["openai"], 1)
            with self.assertRaisesRegex(SurveyPause, "openai_budget"):
                self.store.reserve(campaign, campaign_owner, "agent")

    def test_pause_fences_old_owner_and_restart_keeps_its_checkpoint(self):
        spec={"kind":"street","street":PILOT_STREET}
        job=self.store.submit(spec)
        _,owner,_=self.store.claim()
        with self.store.write() as db:
            db.execute("INSERT INTO segments(job,seq,span) VALUES(?,0,'{}')",(job,))
        self.store.checkpoint(job,owner,0,{"sampled":[1,3]},"phase")
        self.store.reserve(job,owner,"metadata")
        self.store.control(job)
        with self.assertRaises(SurveyPause):
            self.store.reserve(job,owner,"vision")
        newer=Ledger(self.store.path,self.db)
        newer.control(job,resume=True)
        key,fresh,_=newer.claim()
        self.assertEqual(key,job)
        self.assertEqual(json.loads(newer.tasks(job)[0]["work"]),{"sampled":[1,3]})
        self.assertEqual(newer.stats(job)[0],{"metadata":1})
        with self.assertRaises(SurveyPause):
            self.store.checkpoint(job,owner,0,{},"old")
        with self.store.write() as db:
            db.execute("UPDATE jobs SET lease=0 WHERE id=?",(job,))
        self.assertNotEqual(newer.claim()[1],fresh)

    def test_deadline_prevents_charge_and_failed_dispatch_counts_once(self):
        calls=[]
        with count_vision_dispatches(lambda:calls.append(1)), patch("house_number_vision.urlopen",side_effect=OSError):
            with self.assertRaises(VisionError):
                ask_vision("fixture","model","test",{},[],10,deadline=0)
            self.assertEqual(calls,[])
            with self.assertRaises(VisionError):
                ask_vision("fixture","model","test",{},[],10)
        self.assertEqual(calls,[1])

    def test_red_area_waits_for_both_pilots_and_a_real_independent_audit(self):
        def mock_report(i,status):
            return {"jobId":str(i),"doors":[{"addressId":str(i),"status":status}],"sidesObserved":{"1":3,"-1":3},
                    "counts":{"unknownSides":0}}
        reports=[mock_report(1,"reused"),mock_report(2,"verified")]
        self.assertEqual(validate_pilots(reports,{}),"pilot_review_required")
        self.assertEqual(validate_pilots(reports,{("2","2"):0}),"pilot_false_positive")
        self.assertIsNone(validate_pilots(reports,{("2","2"):1}))
        reports[0]["doors"][0]["surveyReason"] = "conflict"
        self.assertEqual(validate_pilots(reports, {("2", "2"): 1}), "pilot_conflict")
        del reports[0]["doors"][0]["surveyReason"]
        self.assertEqual(validate_pilots([{**reports[0], "sidesObserved": {"1": 3}}, reports[1]], {}),
                         "pilot_incomplete")
        self.assertEqual(validate_pilots(reports[:1],{}),"pilot_incomplete")
        self.assertEqual(validate_pilots([mock_report(1,"reused"),mock_report(2,"read")],{}),"pilot_no_new_door")
        area=self.store.submit({"kind":"area"})
        _,owner,_=self.store.claim()
        step_area(self.store,area,owner)
        jobs=self.store.active()
        self.assertEqual({spec.get("street") for _,spec,_ in jobs if spec["kind"]=="street"},set(pilots()))
        self.assertEqual(len(self.store.tasks(area)),2)

    def test_official_trial_is_idempotent_and_keeps_reviewed_pin(self):
        from entrance_review import survey_area
        roads=survey_area()[2]
        coordinates=next(r["coordinates"] for r in roads if r["name"]==PILOT_STREET)
        lng,lat=coordinates[len(coordinates)//2]
        pin={"lng":lng,"lat":lat+.00006}
        pose={"pano":"sample","point":{"lng":lng,"lat":lat},"heading":1,"pitch":0,"zoom":1}
        payload={"street":PILOT_STREET,"houseNumber":"925","entrance":pin,"viewpoint":pose}
        proof={"jobId":"gs-synthetic","literal":"925-J1","evidence":[]}
        with ThreadPoolExecutor(max_workers=2) as pool:
            # Initialize the shared pilot schema before testing the simultaneous upserts.
            save_map_entrance(payload,self.db,survey_proof=proof)
            results=list(pool.map(lambda _:save_map_entrance(payload,self.db,survey_proof=proof),range(2)))
        self.assertTrue(all(row["surveyNew"] for row in results))
        self.assertEqual(len({row["addressId"] for row in results}),1)
        reused=save_map_entrance(payload,self.db,survey_proof={**proof,"jobId":"another-job"})
        self.assertFalse(reused["surveyNew"])
        saved=list_map_addresses({},self.db)["records"]
        self.assertEqual(len(saved),1)
        self.assertEqual(saved[0]["surveyProof"]["jobId"],proof["jobId"])
        self.assertNotEqual(saved[0]["entrance"],pose["point"])

    def test_conflicting_pairs_do_not_release_a_pin_from_old_or_new_survey_results(self):
        pose = {"pano": "p1", "point": {"lng": 1, "lat": 2}, "heading": 15, "pitch": 0}
        observation = {"literal": "18", "pano": "p1", "gateRef": None, "pose": pose, "heading": 15, "capture": {}}
        fresh = read_row("18", [observation], "conflict")
        self.assertEqual(fresh["status"], "conflict")
        spec = {"kind": "address", "street": PILOT_STREET, "number": "18"}
        job = self.store.submit(spec)
        _, owner, _ = self.store.claim()
        old = {**fresh, "status": "reused", "reason": None, "surveyReason": "conflict", "point": pose["point"]}
        report = {"street": PILOT_STREET, "cold": False, "doors": [old], "counts": {"pending": 0, "reused": 1},
                  "completedFrames": 4, "usage": {}, "budget": {}}
        stored = {"report": report, "status": "verified", "entrance": pose["point"], "viewpoint": pose,
                  "entrances": [{"number": "18"}]}
        self.store.transition(job, owner, "complete", result=stored)
        result = snapshot(self.store, job)["result"]
        self.assertEqual((result["status"], result["observed"]["status"]), ("conflict", "conflict"))
        self.assertEqual(result["report"]["counts"], {"pending": 1, "reused": 0})
        self.assertEqual(result["entrances"], [])
        self.assertNotIn("entrance", result)
        self.assertNotIn("viewpoint", result)
        self.assertEqual(json.loads(self.store.get(job)["result"]), stored)

    def archived_interpolation(self):
        street_specification = {"kind": "street", "street": PILOT_STREET}
        street = self.store.submit(street_specification)
        _, owner, _ = self.store.claim()
        def door(number, status, **fields):
            return {"number": number, "status": status, "point": {"lng": int(number), "lat": 1}, **fields}
        doors = [door("18", "reused", observedLiteral="18", surveyReason="conflict",
                      reading={"pano": "observed"}, surveyProof={"jobId": "registry"}),
                 door("20", "inferred", neighbors=["18", "22"]), door("22", "reused"),
                 door("24", "inferred", neighbors=["22", "26"]), door("26", "reused")]
        report = {"street": PILOT_STREET, "jobId": street, "cold": False, "state": "inspected", "doors": doors,
                  "availableFrames": 4, "completedFrames": 4, "failedFrames": 0, "sources": [], "usage": {}, "budget": {},
                  "counts": {"identifiedFrontages": 5, "reused": 3, "inferred": 2, "pending": 0, "newVerified": 0}}
        archived = as_result(street_specification, report)
        self.store.transition(street, owner, "complete", result=archived)
        return street, archived

    def test_disputed_anchor_revokes_only_dependent_numbers_in_archived_street_and_address_results(self):
        street, archived = self.archived_interpolation()
        street_result = snapshot(self.store, street)["result"]
        restored = street_result["report"]
        self.assertEqual([(d["number"], d["status"]) for d in restored["doors"]],
                         [("18", "conflict"), ("22", "reused"), ("24", "inferred"), ("26", "reused")])
        self.assertEqual(restored["doors"][0]["reading"], {"pano": "observed"})
        self.assertNotIn("point", restored["doors"][0])
        self.assertNotIn("surveyProof", restored["doors"][0])
        self.assertEqual(restored["doors"][2], archived["report"]["doors"][3])
        self.assertEqual(restored["counts"], {"identifiedFrontages": 4, "reused": 2, "inferred": 1,
                                             "pending": 2, "newVerified": 0})
        self.assertEqual([e["number"] for e in street_result["entrances"]], ["22", "26"])
        self.assertEqual(json.loads(self.store.get(street)["result"]), archived)

        target = {"kind": "address", "street": PILOT_STREET, "number": "20"}
        address = self.store.submit(target)
        _, owner, _ = self.store.claim()
        self.store.transition(address, owner, "complete", result=as_result(target, archived["report"]))
        address_result = snapshot(self.store, address)["result"]
        self.assertEqual((address_result["status"], address_result["observed"]), ("needs_evidence", {}))

    def test_old_area_and_street_agree_after_an_interpolation_anchor_is_disputed(self):
        street, archived = self.archived_interpolation()
        report = archived["report"]
        restored = snapshot(self.store, street)["result"]["report"]
        area = self.store.submit({"kind": "area"})
        waiting = self.store.submit({"kind": "street", "street": "Jalan Desa Temiang 3"})
        _, owner, _ = self.store.claim()
        with self.store.write() as db:
            db.executemany("INSERT INTO segments(job,seq,span) VALUES(?,?,?)",
                           [(area, i, json.dumps({"child": child})) for i, child in enumerate([street, waiting])])
            db.execute("UPDATE jobs SET state='paused', reason='trial_google_budget' WHERE id=?", (waiting,))
        expected = [summary(restored)]
        self.assertEqual(snapshot(self.store, area)["surveyReports"], expected)
        step_area(self.store, area, owner)
        self.assertEqual(json.loads(self.store.get(area)["result"])["reports"], expected)
        self.assertEqual(snapshot(self.store, area)["result"]["reports"], expected)

        orphan = {**summary(report), "id": "Archived street", "name": "Archived street"}
        old_area = {"status": "survey_area", "reports": [summary(report), orphan]}
        for state, reason in (("waiting", None), ("paused", "engine_error"), ("paused", "user_paused"), ("complete", None)):
            with self.subTest(state=state, reason=reason):
                with self.store.write() as db:
                    db.execute("UPDATE jobs SET state=?,reason=?,result=? WHERE id=?",
                               (state, reason, json.dumps(old_area), area))
                status = snapshot(self.store, area)
                reports = status["surveyReports"] if state == "waiting" else status["result"]["reports"]
                self.assertEqual(reports, [*expected, orphan])
                self.assertEqual(json.loads(self.store.get(area)["result"]), old_area)

        # Some archives also have an independently observed gate at the disputed registry pin.
        with self.store.write() as db:
            measured = {"gates": [report["doors"][i]["point"] for i in (0, 1, 3)]}
            db.execute("INSERT INTO segments(job,seq,span,result) VALUES(?,0,'{}',?)", (street, json.dumps(measured)))
        counts = {**restored["counts"], "identifiedFrontages": 5, "pending": 3}
        self.assertEqual(snapshot(self.store, street)["result"]["report"]["counts"], counts)
        self.assertEqual(snapshot(self.store, area)["result"]["reports"][0]["counts"], counts)

    def test_e2e_worker_without_imagery_completes_and_reopens_without_requests(self):
        bounds=pilots()[PILOT_STREET]
        spec=street_spec({"street":PILOT_STREET,"segment":bounds})
        job=self.store.submit(spec)
        def no_imagery(client,location,radius=12):
            client.reserve("metadata")
            return None
        with patch("google_survey_jobs.google_ready",return_value=True), patch("google_survey_capture.StreetClient.metadata",no_imagery):
            for _ in range(2):
                step_street(self.store,*self.store.claim())
            result=snapshot(self.store,job)["result"]["report"]
        self.assertEqual(result["counts"]["newVerified"],0)
        self.assertEqual(result["sidesObserved"],{"1":0,"-1":0})
        self.assertGreater(result["usage"]["googlePanoramaRequests"],0)
        self.assertEqual(result["counts"]["unknownSides"], 2 * len(result["coverage"]))
        self.assertGreater(result["counts"]["unknownSides"], 0)
        self.assertEqual(result["segment"], bounds)
        self.assertEqual(result["usage"]["googleStaticRequests"],0)
        self.assertFalse(self.db.exists())
        self.assertEqual(self.store.submit(spec),job)
        self.assertIsNone(self.store.claim())
        self.assertEqual(Ledger(self.store.path,self.db).stats(job)[0],{"metadata":result["usage"]["googlePanoramaRequests"]})

    def test_worker_pauses_a_broken_job_and_claims_the_next_one(self):
        first = self.store.submit({"kind": "street", "street": PILOT_STREET})
        second = self.store.submit({"kind": "street", "street": "Jalan Desa Temiang 3"})

        def step(store, job, owner, _spec):
            if job == first:
                with store.write() as db:
                    db.execute("INSERT INTO segments(job,seq,span,work) VALUES(?,0,'{}','{}')", (job,))
                raise ValueError("failed to read checkpoint")
            store.transition(job, owner, "complete", result={})

        # Stop the otherwise persistent worker when it has drained the queue.
        wake = Mock()
        wake.wait.side_effect = StopIteration
        with (patch("google_survey_jobs.step_street", side_effect=step),
              self.assertLogs("google_survey_jobs", "ERROR"), self.assertRaises(StopIteration)):
            work_loop(self.store, wake)
        self.assertEqual(snapshot(self.store, first)["reason"], "engine_error")
        self.assertEqual(self.store.get(second)["state"], "complete")

    def test_frontage_auto_resume_counts_evidence_previews_against_trial_budget(self):
        spec = {"kind": "frontage", "street": PILOT_STREET, "postcode": "70200", "revision": "fixture"}
        job = self.store.submit(spec)
        _, owner, _ = self.store.claim()
        with patch.dict(os.environ, {"ALAMAT_SURVEY_TRIAL_LIMIT": "1"}):
            self.store.reserve_preview(job, "static", separate=True)
            with self.assertRaisesRegex(SurveyPause, "trial_google_budget"):
                self.store.reserve(job, owner, "static")
            self.store.transition(job, owner, "paused", reason="trial_google_budget")
            self.store.control(job, resume=True, automatic=True)
            self.assertIsNone(self.store.claim())
        with patch.dict(os.environ, {"ALAMAT_SURVEY_TRIAL_LIMIT": "2"}):
            self.store.control(job, resume=True, automatic=True)
            self.assertEqual(self.store.claim()[0], job)

    def test_selection_marks_the_two_passes_when_the_segment_number_returns_to_one(self):
        spec = {"kind": "selection", "street": PILOT_STREET, "doorFirst": True}
        job = self.store.submit(spec)

        def scan(_route, _spec, _span, work, _client, _reserve, _checkpoint, *, refine, frontages):
            work.update(initialized=True, firstPassDone=True, shots={})
            return {"doors": []} if refine else None

        with (patch("google_survey_jobs.google_ready", return_value=True),
              patch("google_survey_jobs.plan_segments", return_value=[{"span": [0, 0, 20]}]),
              patch("google_survey_jobs.scan_selection", side_effect=scan)):
            step_street(self.store, *self.store.claim())
            first = self.store.get(job)["progress"]
            step_street(self.store, *self.store.claim())
            second = self.store.get(job)["progress"]
        self.assertIn("首轮取景 · 路段 1/1", first)
        self.assertIn("复拍核对 · 路段 1/1", second)
