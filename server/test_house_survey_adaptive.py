import json
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest.mock import Mock, patch

from shapely.geometry import shape

from house_survey import SurveyService
from house_survey_camera import CameraAction, ViewAssessment
from house_survey_fixture import FixtureSurvey, coords, outline, point, rectangle
from house_survey_geometry import SurveyGeometry
from house_survey_prediction import predict_row, predictions
from house_survey_search import HouseInspection
from house_survey_store import SurveyStore


class AdaptiveSurveyTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = SurveyStore(self.root / "db.sqlite", self.root / "evidence")

    def test_empty_first_pose_can_resume_and_use_more_than_three_photos(self):
        inspected = []

        class TestCamera(FixtureSurvey):
            vision_model = "test-vision"

            def outlines(self, _):
                return [outline(3, 18)]

            def native_frame(self, pose):
                return self.frame({**pose, "role": "detail" if pose["fov"] <= 17 else pose["role"]})

            def choose_survey_action(self, *, role, frames, stations, history, lessons):
                raw, caption, _ = frames[0]
                fov = float(re.search(r"field of view ([\d.]+) degrees", caption)[1])
                openings = self.openings(raw, "")
                result = self.read(raw, "")
                inspected.append((role, fov, lessons))
                state = {"not_visible": "clear_no_marker", "unreadable": "blurred", "visible": "legible"}[result["state"]]
                surface = "gate" if role == "exterior" else role
                proposed = ViewAssessment(state=state, surface=surface, opening=openings[surface], plaque=result["box"],
                                          number=result["literal"], cue="gatepost", street_marking=None)
                action = CameraAction(kind="native" if state == "blurred" else "finish_surface", region=result["box"],
                                      station=None, fov=24 if fov > 30 else 16)
                return proposed, action

            def blind_read(self, raw, box):
                return {"number": self.read(raw, "")["literal"], "streetMarking": None}, raw

            def verify_plate_house(self, raw, *_args):
                return {"sameHouse": True, "surface": self.read(raw, "")["surface"]}

        run = self.store.create("adaptive-fixture", "fixture", rectangle(13, 4, 23, 26), coords(13, 5))
        service = SurveyService(self.store, lambda _: TestCamera)
        self.assertTrue(service.step())
        self.assertTrue(service.step())
        row, worker = self.store.claim()
        home, = self.store.houses(run)
        self.store.prepare_shot(run, worker, home["id"], 1, "exterior", None, reason="no_station")
        self.store.finish_capture(run, worker, home["id"], None)
        self.store.release(run, worker)
        for _ in range(50):
            if not service.step():
                break
            # Reload the service and store after the first missed photo to exercise the checkpoint.
            if self.store.snapshot(run)["phase"] == "read":
                service = SurveyService(SurveyStore(self.store.path, self.store.evidence), lambda _: TestCamera)
        result = self.store.snapshot(run)
        home, = result["houses"]
        self.assertEqual(result["state"], "completed", result["problem"])
        self.assertIsNone(home["shots"][0]["pose"])
        self.assertGreater(home["result"]["attempt"], 3)
        self.assertEqual((home["effective"]["plate"], home["result"]["captureSource"]), ("16B", "native"))
        self.assertEqual(home["shots"][0]["role"], "exterior")
        self.assertEqual(inspected[-1][0], "gate")
        self.assertEqual(home["gateResult"]["reason"], "no_station")
        self.assertEqual(result["readRound"], 3)
        self.assertTrue(home["result"]["ownershipVerified"])
        lesson, = self.store.camera_lessons(run)
        self.assertEqual((lesson["surface"], lesson["method"], lesson["cue"]), ("gate", "native", "gatepost"))
        self.assertNotIn("16B", str(lesson))
        self.assertTrue(self.store.zoom_photo(run, home["shots"][-1]["reading"]["zoom"]["filename"]))

    def test_single_house_recheck_confirms_blind_read_and_keeps_hint_and_manual_decision(self):
        home, camera, store, run = self.inspect_recheck("40", "A40")
        result = home["result"]
        self.assertEqual((result["reason"], result["plate"], result["blindLiteral"], home["effective"]["plate"]),
                         ("confirmed", "A40", "A40", "A40"))
        self.assertTrue(result["ownershipVerified"] and result["readsAgreed"])
        self.assertEqual(result["hintCheck"], {"status": "different", "expected": "40", "observed": "A40"})
        self.assertEqual(result["streetMarking"], "J3")
        zoom = home["shots"][0]["reading"]["zoom"]
        self.assertEqual((zoom["reason"], store.zoom_photo(run, zoom["filename"])), ("confirmed", b"crop"))
        camera.blind_read.assert_called_once_with(b"frontage", [475, 470, 525, 530])
        home, *_ = self.inspect_recheck("A40", "A40", manual="40B")
        self.assertEqual(home["result"]["hintCheck"]["status"], "matched")
        self.assertEqual((home["result"]["plate"], home["effective"]["plate"]), ("A40", "40B"))
        self.assertEqual(home["reviews"][-1]["action"], "corrected")

    def test_recheck_rejects_neighbor_and_disagreeing_blind_read_even_if_hint_matches(self):
        for kwargs, blind_calls in (({"neighbor": "A40"}, 0), ({"owned": False}, 0), ({"crop_number": "40"}, 1)):
            with self.subTest(**kwargs):
                home, camera, *_ = self.inspect_recheck("A40", "A40", **kwargs)
                self.assertIsNone(home["effective"]["plate"])
                self.assertNotEqual(home["shots"][0]["reading"]["reason"], "confirmed")
                self.assertEqual(camera.blind_read.call_count, blind_calls)

    def inspect_recheck(self, hint, literal, *, manual=None, neighbor=None, owned=True, crop_number=None):
        area = rectangle(-7, 4, 16, 26)
        homes = [outline(1, 0), outline(2, 9)]
        camera = Mock(vision_model="test-vision")
        observation = ViewAssessment(state="legible", surface="door", opening=None, plaque=[475, 470, 525, 530],
                                     number=literal, street_marking="J3", cue="doorframe")
        camera.choose_survey_action.return_value = observation, CameraAction(kind="finish_surface", region=None,
                                                                            station=None, fov=None)
        camera.verify_plate_house.return_value = {"sameHouse": owned, "surface": "door"}
        camera.blind_read.return_value = ({"number": crop_number or literal, "streetMarking": "JLN 3"}, b"crop")
        nonce = f"recheck-{manual}-{neighbor}-{owned}-{crop_number}"
        run = self.store.create(nonce, "google", area, coords(0, 4), plan=(homes, [], []))
        target = homes[1]
        with self.store.write() as db:
            db.execute("UPDATE survey_runs SET state='completed',phase='complete' WHERE id=?", (run,))
            db.execute("UPDATE survey_houses SET capture_done=1,read_done=1 WHERE run=?", (run,))
        for home, number in zip(homes, (neighbor, manual)):
            if number:
                self.store.save_review(run, home["id"], {"action": "corrected", "literal": number}, None)
        service = SurveyService(self.store, lambda _: camera)
        with patch("house_survey.require_live_mode"):
            service.recheck_house(run, target["id"], {"number": hint})
        _, owner = self.store.claim("google")
        pose = {"point": coords(9, 0), "pano": "road", "pitch": 0., "heading": 0., "fov": 60., "role": "door"}
        self.store.prepare_shot(run, owner, target["id"], 2, "door", pose)
        self.store.save_photo(run, owner, target["id"], 2, "jpg", b"frontage")
        inspection = HouseInspection(self.store, run, owner, camera, SurveyGeometry(shape(area)), target,
                                     [], self.store.houses(run)[1], 2)
        with patch.object(inspection, "options", return_value=[]):
            inspection.inspect(inspection.photos[0])
        recovered = SurveyStore(self.store.path, self.store.evidence)
        home = recovered.snapshot(run)["houses"][1]
        self.store.release(run, owner, done=True)
        return home, camera, recovered, run

    def test_transient_service_failure_waits_and_preserves_queue(self):
        run = self.store.create("adaptive-retry", "google", rectangle(13, 4, 23, 26), coords(13, 5))
        _, owner = self.store.claim("google")
        self.store.release(run, owner, problem={"code": "google_unavailable", "message": "temporary"})
        snapshot = self.store.snapshot(run)
        self.assertEqual(snapshot["state"], "queued")
        self.assertIsNone(self.store.claim("google")[0])
        with patch("house_survey_store.time", return_value=time() + 10):
            row, owner = self.store.claim("google")
            self.assertEqual(row["id"], run)
            self.store.release(run, owner)
        self.assertIsNone(self.store.snapshot(run)["problem"])

    def test_merge_rerun_keeps_the_selection_and_other_homes(self):
        class LocalGoogle:
            @staticmethod
            def check_access():
                pass

        area, start = rectangle(-5, 4, 24, 26), coords(-5, 5)
        originals = [outline(1, 0), outline(2, 9), outline(3, 18)]
        old = self.store.create("previous-corner", "google", area, start, plan=(originals, [], []))
        with self.store.write() as db:
            db.execute("UPDATE survey_runs SET phase='complete', state='completed' WHERE id=?", (old,))
        service = SurveyService(self.store, lambda _: LocalGoogle)
        with patch("house_survey.require_live_mode"):
            run = service.rerun(old, {"requestId": "merged-corner-001", "mergeHouseIds": [h["id"] for h in originals[:2]]})
        self.assertEqual(run["selection"], self.store.snapshot(old)["selection"])
        self.assertEqual(run["start"], start)
        self.assertEqual(run["progress"]["total"], 2)
        self.assertEqual(run["houses"][0]["previousOrders"], [1, 2])
        self.assertEqual(run["houses"][1]["id"], originals[2]["id"])
        self.assertEqual(run["houses"][1]["previousOrders"], [3])
        self.assertEqual(self.store.snapshot(old)["progress"]["total"], 3)

    def test_predictions_fit_the_observed_endpoints_and_keep_duplicate_camera_frames_in_order(self):
        def row(length):
            return [({"id": str(i), "seq": i}, {}) for i in range(1, length + 1)]

        correct = row(6)
        correct[0][1].update(plate="68", ownershipVerified=True)
        correct[-1][1].update(plate="58", ownershipVerified=True)
        guesses = predict_row(correct)
        self.assertEqual([guess["plate"] for guess in guesses.values()], ["66", "64", "62", "60"])
        self.assertTrue(all("plate" not in result for _, result in correct[1:-1]))
        extended = row(8)
        extended[2][1].update(plate="68", ownershipVerified=True)
        extended[-2][1].update(plate="60", ownershipVerified=True)
        all_guesses = predict_row(extended)
        self.assertEqual([all_guesses[str(i)]["plate"] for i in (1, 2, 4, 5, 6, 8)],
                         ["72", "70", "66", "64", "62", "58"])
        self.assertTrue(all_guesses["1"]["extrapolated"] and all_guesses["8"]["extrapolated"])

        conflict = row(8)
        conflict[0][1].update(plate="68", ownershipVerified=True)
        conflict[-1][1].update(plate="58", ownershipVerified=True)
        self.assertEqual(predict_row(conflict), {})
        correct[3][1].update(sharedGateWith=5)
        correct[4][1].update(sharedGateWith=4)
        estimates = predict_row(correct)
        self.assertEqual([estimates[str(i)]["plate"] for i in (4, 5)], ["62", "60"])
        for i in (4, 5):
            self.assertEqual(estimates[str(i)]["anchors"], [{"order": 1, "plate": "68"}, {"order": 6, "plate": "58"}])
            self.assertFalse(estimates[str(i)]["extrapolated"])
            self.assertNotIn("plate", correct[i - 1][1])

        one_gate_to_review = row(9)
        for i, plate in ((0, "68"), (5, "58"), (7, "54")):
            one_gate_to_review[i][1].update(plate=plate, ownershipVerified=True)
        one_gate_to_review[3][1].update(sharedGateWith=5)
        estimates = predict_row(one_gate_to_review)
        self.assertEqual(estimates["2"]["plate"], "66")
        self.assertEqual(estimates["9"]["plate"], "52")
        self.assertEqual(estimates["4"]["plate"], "62")

    def test_contrary_anchors_only_estimate_locally_and_respect_review(self):
        row = [({"id": str(i), "seq": i}, {}) for i in range(1, 10)]
        for i, plate in ((2, "68"), (5, "62"), (8, "59")):
            row[i - 1][1].update(plate=plate, ownershipVerified=True)
        row[3][1]["rejectedByReviewer"] = True
        estimates = predict_row(row)
        self.assertEqual({i: guess["plate"] for i, guess in estimates.items()}, {"3": "66", "6": "61", "7": "60"})
        row[1][1]["streetMarking"] = "J3"
        row[7][1]["streetMarking"] = "J4"
        self.assertEqual(predict_row(row), {})
        row[7][1]["streetMarking"] = "J3"
        row[4][1]["plate"] = "62A"
        self.assertEqual(predict_row(row), {})

    def test_prefixed_literals_keep_original_spelling_and_use_a_verified_numeric_progression(self):
        row = [({"id": str(i), "seq": i}, {}) for i in range(12, 19)]
        for i, literal in ((12, "46"), (13, "B44"), (15, "A40"), (16, "38"), (17, "36")):
            row[i - 12][1].update(plate=literal, ownershipVerified=True)
        guesses = predict_row(row)
        self.assertEqual({key: value["plate"] for key, value in guesses.items()}, {"14": "42", "18": "34"})
        self.assertEqual(guesses["14"]["anchors"], [{"order": 13, "plate": "B44"}, {"order": 15, "plate": "A40"}])
        for _, result in (row[0], row[4], row[5]):
            result.clear()
        self.assertEqual(predict_row(row), {})

    def test_two_readable_numbers_cover_adjacent_parcels_with_widely_spaced_gates(self):
        geo = SurveyGeometry(shape(rectangle(-6, 4, 78, 26)))
        homes = []
        partial = {"reason": "partial_plate", "ownershipVerified": True, "readsAgreed": True, "visiblePrefix": "29"}
        for order in range(1, 10):
            x = (order - 1) * 9
            gate = x + (-1 if order % 2 else 1)
            target = {**outline(order, x), "frontage": [point(gate - 1.5, 6), point(gate + 1.5, 6)]}
            homes.append({"id": str(order), "seq": order, "target": json.dumps(target), "result": None})
        for order, plate in ((1, "33"), (7, "21")):
            homes[order - 1]["result"] = json.dumps({"plate": plate, "ownershipVerified": True})
        homes[2]["result"] = json.dumps(partial)
        estimates = predictions(geo, homes)
        self.assertEqual({key: guess["plate"] for key, guess in estimates.items()},
                         {"2": "31", "4": "27", "5": "25", "6": "23", "8": "19", "9": "17"})
        self.assertEqual(estimates["2"]["anchors"], [{"order": 1, "plate": "33"}, {"order": 7, "plate": "21"}])
        self.assertTrue(estimates["9"]["extrapolated"])

        homes[8]["result"] = json.dumps({"plate": "17", "ownershipVerified": True})
        self.assertEqual({key: guess["plate"] for key, guess in predictions(geo, homes).items()},
                         {"2": "31", "4": "27", "5": "25", "6": "23", "8": "19"})
        homes[2]["result"] = json.dumps({**partial, "visiblePrefix": "28"})
        self.assertEqual({key: guess["plate"] for key, guess in predictions(geo, homes).items()}, {"8": "19"})

    def test_predictions_cross_a_clipped_straight_road_but_not_a_turn_or_gap(self):
        geo = SurveyGeometry(shape(rectangle(-6, 4, 32, 26)))
        def estimates(next_road):
            homes = []
            for order, plate in ((1, "33"), (2, None), (3, "29")):
                road = [point(-15, 0), point(1, 0)] if order < 3 else next_road
                target = {**outline(order, (order - 1) * 9), "road": road, "street": None}
                result = {"plate": plate, "ownershipVerified": True} if plate else {}
                homes.append({"id": str(order), "seq": order, "target": json.dumps(target), "result": json.dumps(result)})
            return {key: p["plate"] for key, p in predictions(geo, homes).items()}

        self.assertEqual(estimates([point(30, 0), point(.5, 0)]), {"2": "31"})
        self.assertEqual(estimates([point(1, 0), point(15, -12)]), {})
        self.assertEqual(estimates([point(5, 0), point(30, 0)]), {})

    def test_adjacent_gates_on_different_parallel_roads_do_not_join_one_number_sequence(self):
        geo = SurveyGeometry(shape(rectangle(-6, 4, 32, 26)))
        homes = []
        for order, plate in ((1, "33"), (2, None), (3, "29")):
            target = {**outline(order, (order - 1) * 9), "street": None}
            if order > 1:
                target["road"] = [point(-15, -5), point(85, -5)]
            result = {"plate": plate, "ownershipVerified": True} if plate else {}
            homes.append({"id": str(order), "seq": order, "target": json.dumps(target), "result": json.dumps(result)})
        self.assertEqual(predictions(geo, homes), {})

    def test_forecasts_stop_at_overlapping_footprints_or_a_street_change(self):
        geo = SurveyGeometry(shape(rectangle(-6, 4, 66, 26)))
        def home(seq, x, street):
            target = {**outline(seq, x), "street": street}
            return {"id": str(seq), "seq": seq, "target": json.dumps(target), "result": None}
        row = [home(i, x, "Jalan A") for i, x in enumerate((0, 9, 18, 18, 27, 36, 45), 1)]
        for seq, plate in ((1, "68"), (2, "66"), (6, "58"), (7, "56")):
            row[seq - 1]["result"] = json.dumps({"plate": plate, "ownershipVerified": True})
        estimates = predictions(geo, row)
        self.assertEqual({key: guess["plate"] for key, guess in estimates.items()}, {"5": "60"})
        row = [home(i, (i - 1) * 9, street) for i, street in enumerate(("Jalan A", None, "Jalan B", "Jalan B"), 1)]
        row[0]["result"] = json.dumps({"plate": "68", "ownershipVerified": True})
        row[-1]["result"] = json.dumps({"plate": "62", "ownershipVerified": True})
        self.assertEqual(predictions(geo, row), {})
