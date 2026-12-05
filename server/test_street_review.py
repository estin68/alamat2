import json
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image
from shapely.geometry import LineString, MultiLineString, Point, box, mapping

from street_review import (STREET_SIDE_METERS, frontage_point, register_batch, register_survey_batch,
                           review_data, review_frontage_locator, save_feedback)


class StreetReviewTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "registry.sqlite3"
        self.batch = "jalan-test-2"
        case = {"number": 1, "lat": 2.760488, "lng": 101.9343666, "heading": 180, "fov": 48}
        register_batch(self.path, self.batch, "Jalan Test 2",
                       [case, {**case, "number": 2, "ocr": "52"}, {**case, "number": 3, "ocr": "15/12"}])

    def submit(self, action, *, frame=1, revision=None, literal=None, note=""):
        return save_feedback(self.path, {"batch": self.batch, "frame": frame, "revision": revision,
                                         "action": action, "literal": literal, "note": note})

    def confirmed(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT literal FROM confirmed_street_plates ORDER BY frame").fetchall()

    def test_missed_plate_can_be_corrected_and_withdrawn(self):
        self.assertEqual(self.submit("missed", literal="60/1")["status"], "invalid_number")
        first = self.submit("missed", literal="60/2")
        self.assertEqual(self.confirmed(), [("60/2",)])
        self.assertEqual(self.submit("unreadable")["status"], "stale")
        changed = self.submit("missed", revision=first["revision"], literal="62/2")
        self.assertEqual(review_data(self.path, self.batch)["photos"][0]["literal"], "62/2")
        self.assertEqual(self.confirmed(), [("62/2",)])
        self.submit("pending", revision=changed["revision"])
        self.assertEqual(self.confirmed(), [])
        self.assertEqual(review_data(self.path, self.batch)["photos"][0]["action"], "pending")

    def test_correct_reuses_machine_read_and_photo_issue_preserves_note(self):
        self.assertEqual(self.submit("correct")["status"], "invalid_number")
        self.assertEqual(self.submit("correct", frame=2, literal="99")["literal"], "52")
        self.submit("other", note="No front door in frame")
        frames = review_data(self.path, self.batch)["photos"]
        self.assertEqual((frames[0]["lat"], frames[0]["note"]), (2.760488, "No front door in frame"))
        self.assertEqual(self.confirmed(), [("52",)])

    def test_demo_suffix_keeps_raw_read_until_human_confirms(self):
        item = review_data(self.path, self.batch)["photos"][2]
        self.assertEqual((item["observed"], item["rawObserved"]), ("15/J2", "15/12"))
        self.assertEqual(self.confirmed(), [])
        saved = self.submit("correct", frame=3)
        self.assertEqual((saved["literal"], saved["action"]), ("15/12", "literal_only"))
        self.assertEqual(self.confirmed(), [])
        self.assertEqual(self.submit("missed", frame=3, revision=saved["revision"], literal="15/J2")["literal"], "15/J2")
        self.assertEqual(self.confirmed(), [("15/J2",)])

    def test_capture_provenance_survives_human_correction(self):
        batch = "selection-test"
        note = "同一机位复取\n原读文字 · No. 6"
        register_batch(self.path, batch, "Jalan Test 2", [
            {"number": 24, "lat": 2.76, "lng": 101.93, "heading": 292, "fov": 48,
             "ocr": "6", "captureNote": note},
        ])
        saved = save_feedback(self.path, {"batch": batch, "frame": 24, "revision": None,
                                          "action": "missed", "literal": "8", "note": "看清门牌"})
        self.assertEqual(saved["status"], "saved")
        frame, = review_data(self.path, batch)["photos"]
        self.assertEqual((frame["captureNote"], frame["observed"], frame["literal"], frame["note"]),
                         (note, "6", "8", "看清门牌"))

    def test_unassigned_plate_shows_original_read_and_requires_feedback(self):
        batch = "recovered-plate"
        bounds = [856, 414, 886, 442]
        register_batch(self.path, batch, "Jalan Test 2", [
            {"number": 1, "lat": 2.76, "lng": 101.93, "heading": 292, "fov": 48,
             "ocr": "11/2", "contextBox": bounds},
        ])
        photo, = review_data(self.path, batch)["photos"]
        self.assertEqual((photo["observed"], photo["contextBox"], photo["action"]), ("11/2", bounds, None))
        self.assertEqual(self.confirmed(), [])
        reply = save_feedback(self.path, {"batch": batch, "frame": 1, "revision": None,
                                          "action": "correct", "literal": None, "note": ""})
        self.assertEqual(reply["literal"], "11/2")
        self.assertEqual(self.confirmed(), [("11/2",)])

    def test_review_marker_follows_the_photo_to_a_roof_or_the_street_side(self):
        street = "Jalan Test"
        road = MultiLineString([[(-50, 0), (50, 0)]])
        bound = box(-50, -35, 50, 35)
        band = road.buffer(STREET_SIDE_METERS, cap_style="flat")
        camera = Point(0, -1)
        roofs = [(street, box(-4, 7, 4, 15)), (street, box(-4, -15, 4, -8))]
        point, source = frontage_point(camera, 0, street, road, roofs, LineString(), bound, band)
        self.assertEqual(source, "outline")
        self.assertAlmostEqual(point.y, 7)
        point, source = frontage_point(camera, 180, street, road, roofs[:1], LineString(), bound, band)
        self.assertEqual(source, "street_side")
        self.assertAlmostEqual(point.y, -STREET_SIDE_METERS)

    def test_review_marker_does_not_follow_the_street_or_cross_another_road(self):
        street = "Jalan Test"
        road = MultiLineString([[(-50, 0), (50, 0)]])
        band = road.buffer(STREET_SIDE_METERS, cap_style="flat")
        limit = box(-50, -35, 50, 35)
        roofs = [(street, box(-4, 7, 4, 15))]
        crossroad = LineString([(-10, 4), (10, 4)])
        self.assertIsNone(frontage_point(Point(0, 0), 0, street, road, roofs, crossroad, limit, band))
        self.assertIsNone(frontage_point(Point(0, 5.2), 88, street, road, [], LineString(), limit, band))

    def test_wide_review_without_a_plaque_box_does_not_choose_the_center_house(self):
        street = "Jalan Test"
        metres = 111_320
        road = LineString([(-50 / metres, 0), (50 / metres, 0)])
        houses = [box(left / metres, 10 / metres, right / metres, 16 / metres)
                  for left, right in ((-2.5, 2.5), (3, 8))]
        inventory = ({street: [{"geometry": mapping(road)}]},
                     {street: [{"geometry": mapping(house)} for house in houses]}, [], box(-1, -1, 1, 1), [])
        with patch("street_review.inventory", return_value=inventory):
            locate = review_frontage_locator(street)
        camera = {"lng": 0., "lat": 0.}
        self.assertEqual(locate(camera, 0, 48, None, 0)["frontageEstimate"]["source"], "street_side")
        self.assertEqual(locate(camera, 0, 48, [945, 440, 995, 500]), {"capturePoint": camera})
        plaque = locate(camera, 0, 48, [945, 440, 995, 500], 0)["frontageEstimate"]
        self.assertEqual(plaque["source"], "outline")
        self.assertGreater(plaque["point"]["lng"] * metres, 3.)

    def test_review_locator_projects_a_pitched_frame_toward_the_right_facade(self):
        street = "Jalan Test"
        metres = 111_320
        road = LineString([(-50 / metres, 0), (50 / metres, 0)])
        houses = [box(left / metres, 10 / metres, right / metres, 16 / metres)
                  for left, right in ((1, 5), (5, 9))]
        inventory = ({street: [{"geometry": mapping(road)}]},
                     {street: [{"geometry": mapping(house)} for house in houses]}, [], box(-1, -1, 1, 1), [])
        with patch("street_review.inventory", return_value=inventory):
            locate = review_frontage_locator(street)
        camera = {"lng": 0., "lat": 0.}
        plaque = [738, 865, 762, 885]
        self.assertNotIn("frontageEstimate", locate(camera, 0, 70, plaque))
        estimate = locate(camera, 0, 70, plaque, -32)["frontageEstimate"]
        self.assertEqual(estimate["source"], "outline")
        self.assertGreater(estimate["point"]["lng"] * metres, 5.)

    def test_unlocalized_pitched_frame_covers_the_right_neighbor(self):
        street = "Jalan Test"
        metres = 111_320
        road = LineString([(-50 / metres, 0), (50 / metres, 0)])
        houses = [box(left / metres, 6 / metres, right / metres, 16 / metres)
                  for left, right in ((-4, 2.9), (2.9, 6))]
        inventory = ({street: [{"geometry": mapping(road)}]},
                     {street: [{"geometry": mapping(house)} for house in houses]}, [], box(-1, -1, 1, 1), [])
        with patch("street_review.inventory", return_value=inventory):
            locate = review_frontage_locator(street)
        camera = {"lng": 0., "lat": 0.}
        self.assertEqual(locate(camera, 0, 48, None, 0)["frontageEstimate"]["source"], "outline")
        self.assertEqual(locate(camera, 0, 48, None, -39), {"capturePoint": camera})

    def test_legacy_batch_reads_before_the_next_write_migrates_camera_pitch(self):
        self.assertEqual(self.submit("correct", frame=2)["literal"], "52")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("ALTER TABLE street_review_frames DROP COLUMN pitch")
            db.execute("DROP TABLE street_review_capture_notes")
        self.assertEqual(self.confirmed(), [("52",)])
        frames = review_data(self.path, self.batch)["photos"]
        self.assertIsNone(frames[1]["pitch"])
        self.assertEqual(frames[1]["literal"], "52")
        self.assertEqual(review_data(self.path, self.batch, frame=2)["photos"], [frames[1]])
        self.assertEqual(review_data(self.path, self.batch, frame=99)["photos"], [])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertNotIn("pitch", [row[1] for row in db.execute("PRAGMA table_info(street_review_frames)")])
        self.assertEqual(self.submit("missed", frame=1, literal="50")["status"], "saved")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertIn("pitch", [row[1] for row in db.execute("PRAGMA table_info(street_review_frames)")])
        self.assertEqual(self.confirmed(), [("50",), ("52",)])

    def test_survey_export_checks_both_digests_and_preserves_review_on_repeat(self):
        job = "gs-" + "a" * 32
        folder = self.path.parent / job
        facade = {"point": {"lat": 2.76, "lng": 101.93}, "heading": 292, "pitch": -12, "fov": 48}
        detail = {**facade, "heading": 310, "fov": 16}
        read = {"firstPose": facade, "digest": "detail", "unassignedPlate": {
            "literal": "11/12", "box": [282, 63, 324, 98], "contextBox": [512, 256, 544, 288],
            "contextDigest": "facade",
        }}
        store = SimpleNamespace(get=lambda _: {"state": "complete", "spec": json.dumps({"street": "Jalan Test 2"})},
                                tasks=lambda _: [{"work": json.dumps({"shots": {"shot": {"pose": detail, "read": read}}})}])
        with (Image.new("RGB", (640, 640)) as full, Image.new("RGB", (640, 640), "red") as close,
              patch("street_review.media_folder", return_value=folder)):
            client = SimpleNamespace(image=Mock(side_effect=[(full, "facade"), (close, "changed")]))
            with self.assertRaisesRegex(ValueError, "close-up.*unavailable or changed"):
                register_survey_batch(self.path, store, job, client)
            self.assertIsNone(review_data(self.path, job))
            self.assertFalse(folder.exists())

            client.image.side_effect = [(full, "facade"), (close, "detail")]
            frame, = register_survey_batch(self.path, store, job, client)["photos"]
            self.assertEqual((frame["observed"], frame["contextBox"]), ("11/12", [800, 400, 850, 450]))
            self.assertEqual(frame["pitch"], -12)
            self.assertTrue(frame["hasDetail"])
            with Image.open(folder / "1.jpg") as wide_image, Image.open(folder / "1-detail.jpg") as crop:
                self.assertEqual(wide_image.size, (640, 640))
                self.assertEqual(crop.size, (210, 189))
                self.assertGreater(crop.getpixel((0, 0))[0], 240)
            payload = {"batch": job, "frame": 1, "revision": None, "action": "correct", "literal": None, "note": ""}
            saved = save_feedback(self.path, payload)
            self.assertEqual((saved["literal"], saved["action"]), ("11/12", "literal_only"))
            self.assertEqual(self.confirmed(), [])

            client.image.reset_mock()
            self.assertEqual(register_survey_batch(self.path, store, job, client)["photos"][0]["revision"], saved["revision"])
            client.image.assert_not_called()
