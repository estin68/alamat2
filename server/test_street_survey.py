import json
import math
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from threading import Event
from time import monotonic
from unittest.mock import patch

from PIL import Image
from shapely.geometry import LineString, MultiLineString, Point, box

from facade_transcription import read_frontage
from house_number_vision import VisionError
from street_survey import (PILOT_STREET, camera_cells, catalog, estimate_missing, identify, route_cells,
                           saved_photo, saved_progress, verify_number)


def geo(point):
    return {"lng": point.x, "lat": point.y}


def bearing(camera, target):
    return math.degrees(math.atan2(target[0] - camera[0], target[1] - camera[1])) % 360


class StreetSurveyTests(unittest.TestCase):
    def test_focus_rereads_unreadable_plaque_and_skips_watermark(self):
        gate = [160, 320, 510, 870]
        scene = {"entrances": [gate], "marks": [{"text": None, "view": "full", "surface": "pillar",
                  "box": [100, 400, 160, 450], "entranceIndex": 0, "appearance": None}]}
        readings = [scene, {"text": "18-J1", "surface": "plaque", "box": [200, 300, 800, 700], "gateBox": gate},
                    {"text": None, "surface": "other", "box": None, "gateBox": None}]
        requests = []
        with Image.new("RGB", (1000, 600)) as photo, patch("facade_transcription.ask_vision", side_effect=readings) as vision:
            result = read_frontage(photo, "fixture", monotonic() + 10, lambda: requests.append(1),
                                   hints=[(100, 240, 160, 270), (700, 380, 740, 398)])
        self.assertEqual([(mark["text"], mark["gate"]) for mark in result["plates"]], [("18-J1", gate)])
        self.assertEqual(len(requests), 3)
        for call in vision.call_args_list:
            prompt = call.args[4][0]["text"]
            self.assertNotIn("18-J1", prompt)
            self.assertNotIn("202", prompt)

    def test_real_202_can_read_from_an_ocr_region_that_scene_pass_missed(self):
        scene = {"entrances": [], "marks": []}
        gate = [160, 320, 510, 870]
        answer = {"text": "202", "surface": "wall", "box": [0, 0, 70, 70], "gateBox": gate}
        with Image.new("RGB", (1000, 600)) as photo, patch("facade_transcription.ask_vision", side_effect=[scene, answer]), \
                patch("facade_transcription.recognize_line", return_value="202"):
            result = read_frontage(photo, "fixture", monotonic() + 10, lambda: None, hints=[(100, 240, 160, 270)])
        self.assertEqual(result["plates"][0]["text"], "202")
        self.assertEqual(result["plates"][0]["box"], (100, 240, 160, 270))
        self.assertEqual(result["plates"][0]["gate"], gate)

        with Image.new("RGB", (1000, 600)) as photo, patch("facade_transcription.ask_vision", side_effect=[scene, answer]), \
                patch("facade_transcription.recognize_line", return_value="203"):
            result = read_frontage(photo, "fixture", monotonic() + 10, lambda: None, hints=[(100, 240, 160, 270)])
        self.assertFalse(result["plates"])

    def test_a_failed_crop_keeps_the_other_plates_in_a_partial_frame(self):
        scene = {"entrances": [], "marks": []}
        detail = {"text": "42", "box": [200, 200, 800, 800], "gate": None, "surface": "plaque"}
        hints = [(100, 240, 160, 270), (700, 350, 750, 375)]
        with Image.new("RGB", (1000, 600)) as photo, patch("facade_transcription.ask_vision", return_value=scene) as wide:
            args = (photo, "fixture", monotonic() + 10, lambda: None)
            with patch("facade_transcription.read_focused_plate", side_effect=[VisionError("timeout"), detail]):
                partial = read_frontage(*args, hints=hints)
            self.assertFalse(partial["complete"])
            self.assertEqual([plate["text"] for plate in partial["plates"]], ["42"])
            wide.assert_called_once()

    def test_overlapping_detections_keep_the_scene_gate_when_the_best_text_has_no_gate(self):
        gate = [100, 200, 450, 850]
        mark = {"text": "18", "view": "full", "surface": "plaque", "box": [100, 300, 150, 350],
                "entranceIndex": None}
        scene = {"entrances": [gate], "marks": [{**mark, "text": None, "entranceIndex": 0}, mark]}
        detail = {"text": "18", "box": [100, 300, 150, 350], "gate": [540, 200, 900, 850], "surface": "plaque"}
        with (Image.new("RGB", (1000, 600)) as photo, patch("facade_transcription.ask_vision", return_value=scene),
              patch("facade_transcription.read_focused_plate", return_value=detail)):
            plate, = read_frontage(photo, "fixture", monotonic() + 10, lambda: None, hints=[])["plates"]
        self.assertEqual(plate["text"], "18")
        self.assertIsNone(plate["gate"])

    def test_old_pilot_segment_report_does_not_replace_whole_street_progress(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "archive.sqlite3"
            with patch.dict(os.environ, {"ALAMAT_ADDRESS_DB": str(path)}):
                segment = catalog()["pilotSegment"]
                street = {"street": PILOT_STREET, "cold": True}
                request = {**street, "segment": segment}
                self.assertIsNone(saved_progress(request)["report"])
                self.assertFalse(path.exists())
                run = json.dumps([1, PILOT_STREET, "landmark", True,
                                  [segment["index"], segment["startMeters"], segment["endMeters"]]])
                report = {"segment": segment, "state": "no_image", "doors": [], "frames": []}
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("CREATE TABLE street_survey_progress(run TEXT PRIMARY KEY, street TEXT, data TEXT)")
                    db.execute("INSERT INTO street_survey_progress VALUES (?, ?, ?)", (run, PILOT_STREET, json.dumps(report)))
                self.assertEqual(saved_progress(request)["report"], report)
                self.assertIsNone(saved_progress(street)["report"])
                with self.assertRaises(ValueError):
                    identify({**request, "segment": {**segment, "endMeters": float("inf")}})

    def test_plaque_reads_require_independent_cameras_and_separate_gate_position(self):
        road = MultiLineString([[(0, 0), (60, 0)]])
        roof = box(10, 13, 33, 19)
        marks = []
        for i, camera in enumerate(((13, .1), (25, .1))):
            marks.append({"digest": str(i), "point": Point(camera), "heading": bearing(camera, (18, 9)),
                          "literal": "14-J1", "number": "14", "coded": True, "photoId": str(i),
                          "image": f"frame-{i}", "box": [.3, .3, .05, .04],
                          "gateHeading": bearing(camera, (19.8, 9)), "gateEvidence": {"image": f"gate-{i}"}})

        def verify(rows, *, match=lambda _: True, neighbor=None):
            return verify_number(rows, road, [roof], lambda x, y: (x, y), geo, box(0, -20, 60, 22),
                                 PILOT_STREET, None, Event(), neighbor, image_match=match)

        first, second = marks
        reason, (gate, facade, _) = verify(marks)
        self.assertIsNone(reason)
        self.assertAlmostEqual(gate.x, 19.8)
        self.assertEqual(len(facade["photos"]), 2)
        self.assertEqual(verify([first]), ("needs_views", None))
        self.assertEqual(verify([{**m, "gateHeading": None} for m in marks]), ("needs_gate_location", None))
        self.assertEqual(verify(marks, match=lambda _: False), ("needs_same_gate", None))
        plain = [{**m, "coded": False, "literal": "14", "physical": True} for m in marks]
        self.assertEqual(verify(plain, neighbor=LineString([(20, 2), (20, 24)])), ("ambiguous_street", None))
        for change in ({"literal": "14"}, {"point": first["point"]}, {"digest": first["digest"]}):
            self.assertIsNone(verify([first, {**second, **change}])[1])
        wrong = {**first, "gateEvidence": {"image": "different gate"}}
        def same_gate(evidence):
            return all(photo["image"] != "different gate" for photo in evidence["photos"])
        self.assertEqual(verify([wrong, second], match=same_gate), ("needs_gate_location", None))
        self.assertIsNotNone(verify([wrong, first, second], match=same_gate)[1])

    def test_survey_evidence_preserves_both_matched_views_with_different_printed_formats(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {
            "ALAMAT_ADDRESS_DB": str(Path(folder) / "registry.sqlite3"),
        }):
            payload = {"street": PILOT_STREET, "number": "18"}
            run = json.dumps([1, PILOT_STREET, "landmark", False])
            report = {"frames": ["first", "second"], "doors": [{"number": "18", "literal": "18-J1",
                       "status": "verified", "photoIds": ["first:0", "second:0"]}]}
            with closing(sqlite3.connect(Path(folder) / "registry.sqlite3")) as db, db:
                db.execute("CREATE TABLE street_survey_progress(run TEXT PRIMARY KEY, street TEXT, data TEXT)")
                db.execute("CREATE TABLE street_survey_frames(run TEXT, frame TEXT, data TEXT, PRIMARY KEY(run,frame))")
                db.execute("INSERT INTO street_survey_progress VALUES (?, ?, ?)", (run, PILOT_STREET, json.dumps(report)))
                db.executemany("INSERT INTO street_survey_frames VALUES (?, ?, ?)", [
                    (run, name, json.dumps({"plates": [{"photoId": name + ":0", "number": "18", "literal": literal}]}))
                    for name, literal in (("first", "18-J1"), ("second", "18"))
                ])
            photos = saved_photo(payload)["door"]["facade"]["photos"]
            self.assertEqual([photo["literal"] for photo in photos], ["18-J1", "18"])

    def test_panorama_cells_only_include_the_two_actual_side_windows(self):
        line = LineString([(0, 0), (54, 0)])
        road = MultiLineString([line])
        cells = route_cells(road, [], geo)
        camera = {"kind": "equirectangular", "point": Point(9, 0), "road_heading": 90}
        self.assertEqual(set(camera_cells(camera, cells, road)), {("1", 1), ("1", -1)})

    def test_narrow_oblique_camera_intersects_the_frontage_between_cell_samples(self):
        road = MultiLineString([[(0, 0), (54, 0)]])
        camera = {"kind": "perspective", "point": Point(0, 0), "heading": 23, "fov": 25}
        self.assertEqual(camera_cells(camera, route_cells(road, [], geo), road), [("1", 1)])

    def test_interpolation_requires_one_gate_between_verified_neighbors_and_no_junction(self):
        line = LineString([(0, 0), (72, 0)])
        road = MultiLineString([line])
        anchors = [{"number": "12", "status": "verified", "point": {"lng": 20, "lat": 10}, "side": 1},
                   {"number": "16", "status": "reused", "point": {"lng": 36, "lat": 10}, "side": 1}]
        project = lambda x, y: (x, y)
        doors = list(anchors)
        estimate_missing(doors, [Point(28, 10)], road, project, geo, route_cells(road, [], geo))
        self.assertEqual(doors[-1]["number"], "14")
        self.assertEqual(doors[-1]["status"], "inferred")
        doors = list(anchors)
        estimate_missing(doors, [Point(28, 10)], road, project, geo, route_cells(road, [Point(29, 0)], geo))
        self.assertEqual(doors, anchors)
