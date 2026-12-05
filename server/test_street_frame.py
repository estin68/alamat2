import base64
import unittest
from io import BytesIO
from math import radians
from types import SimpleNamespace
from unittest.mock import patch

import cv2
import numpy as np
from PIL import Image

from local_house_ocr import read_line
from facade_index import preview
from street_entrance import estimate_street_entrance, intersect_pixels, match_street_plate, project_pixels
from street_frame import read_frame_pixels, read_street_frame, read_vision_frame
from street_survey import compare_marks


class TransientFrameTests(unittest.TestCase):
    def setUp(self):
        self.photo = Image.new("RGB", (640, 480), "white")
        self.addCleanup(self.photo.close)
        self.street = "Jalan Contoh 2"

    def test_lookup_cannot_supply_an_expected_number(self):
        with self.assertRaises(ValueError):
            read_street_frame({"street": self.street, "image": "", "houseNumber": "37"})

    def test_demo_vision_reads_pixels_and_normalizes_the_street_suffix_afterwards(self):
        with BytesIO() as encoded:
            self.photo.save(encoded, format="JPEG")
            image = base64.b64encode(encoded.getvalue()).decode("ascii")
        payload = {"street": self.street, "image": image, "vision": True}
        with patch.dict("os.environ", {"ALAMAT_DEMO_STREET_VISION": "1", "OPENAI_API_KEY": "fixture"}), \
                patch("street_frame.blind_transcribe", return_value={
                    "text": "37-J2", "agrees": True, "surface": "pillar", "box": (200, 90, 240, 111),
                }) as blind:
            read = read_street_frame(payload)
        self.assertEqual((read["number"], read["literal"], read["reader"]), ("37", "37-J2", "openai"))
        self.assertEqual(len(blind.call_args.args), 2)
        self.assertEqual(blind.call_args.args[1], "fixture")
        self.assertEqual(set(blind.call_args.kwargs), {"deadline", "include_conflicts"})

    def test_optical_frame_preserves_a_plaque_location_when_transcriptions_do_not_agree(self):
        with patch.dict("os.environ", {"OPENAI_API_KEY": "fixture"}), \
                patch("street_frame.blind_transcribe", return_value=None), \
                patch("street_frame.ask_vision", side_effect=[{"box": [345, 480, 402, 602]}, {"text": "37"}, {"text": "39"}]):
            result = read_vision_frame(self.photo, self.street, tight=True)
        self.assertEqual(result["status"], "unreadable")
        self.assertAlmostEqual(result["focus"][0], .3735)
        self.assertNotIn("number", result)
        self.assertTrue(result["conflict"])

    def test_a_conflicting_crop_never_becomes_an_independent_plate_read(self):
        with patch.dict("os.environ", {"OPENAI_API_KEY": "fixture"}), \
                patch("street_frame.blind_transcribe", return_value={
                    "text": "37-J2", "secondRead": "39-J2", "surface": "plaque",
                    "box": (200, 90, 240, 111), "agrees": False,
                }), patch("street_frame.ask_vision") as rescue:
            result = read_vision_frame(self.photo, self.street, tight=True)
        self.assertEqual(result["status"], "unreadable")
        self.assertEqual(result["unconfirmedNumbers"], ["37", "39"])
        self.assertTrue(result["conflict"])
        self.assertNotIn("physicalCandidate", result)
        rescue.assert_not_called()

    def test_a_plate_match_uses_surrounding_pixels_at_the_localized_mark(self):
        random = np.random.default_rng(41)
        image = np.full((420, 560), 190, np.uint8)
        for x, y, size, shade in random.integers([115, 75, 3, 20], [430, 345, 12, 235], size=(190, 4)):
            cv2.circle(image, (x, y), size, int(shade), -1)
        for x in (245, 315):
            cv2.rectangle(image, (x - 13, 189), (x + 13, 211), 12, -1)
            cv2.putText(image, "14", (x - 9, 204), cv2.FONT_HERSHEY_SIMPLEX, .39, 255, 1)
        transform = np.array([[.96, -.05, 25], [.08, .97, -10], [.0001, 0, 1]], np.float32)
        alternate = cv2.warpPerspective(image, transform, (560, 420))

        def frame(pixels, center):
            x, y = map(float, center)
            encoded = cv2.imencode(".png", pixels)[1]
            return {"image": base64.b64encode(encoded).decode("ascii"),
                    "box": [(x - 13) / 560, (y - 11) / 420, (x + 13) / 560, (y + 11) / 420]}

        first = frame(image, (245, 200))
        same, duplicate = cv2.perspectiveTransform(np.array([[(245, 200), (315, 200)]], np.float32), transform)[0]
        self.assertEqual(match_street_plate({"frames": [first, frame(alternate, same)]}), {"status": "matched"})
        def survey_preview(pixels, center):
            x, y = map(float, center)
            with Image.fromarray(pixels) as picture:
                return preview(picture, (x - 13, y - 11, x + 13, y + 11))

        first_preview = survey_preview(image, (245, 200))
        self.assertTrue(compare_marks({"photos": [first_preview, survey_preview(alternate, same)]}))
        self.assertFalse(compare_marks({"photos": [first_preview, survey_preview(alternate, duplicate)]}))
        self.assertEqual(match_street_plate({"frames": [first, frame(alternate, duplicate)]}), {"status": "needs_views"})
        self.assertEqual(match_street_plate({"frames": [first, first]}), {"status": "needs_views"})

    def test_camera_position_is_not_an_entrance_measurement(self):
        with BytesIO() as encoded:
            self.photo.save(encoded, format="JPEG")
            data = base64.b64encode(encoded.getvalue()).decode("ascii")
        pose = {"image": data, "point": {"lng": 102, "lat": 3}, "heading": 180, "pitch": -8, "fov": 64}
        other = {**pose, "heading": 170}
        self.assertEqual(estimate_street_entrance({"frames": [pose, other]}), {"status": "needs_views"})

    def test_parallax_recovers_the_front_from_differently_aimed_cameras(self):
        image = np.zeros((480, 640), dtype=np.uint8)
        base = {"image": image, "point": np.array([0, 0]), "angles": tuple(map(radians, [180, -8, 64]))}
        other = {"image": image, "point": np.array([6, 0]), "angles": tuple(map(radians, [216, -12, 64]))}
        facade = np.array([[x, -8, -.8 - .04 * x] for x in range(-3, 4)])
        projected = [np.column_stack(project_pixels(frame, facade[:, :2], facade[:, 2])[:2]) for frame in (base, other)]
        readings, _ = intersect_pixels(base, other, *projected)
        np.testing.assert_allclose(readings, facade, atol=1e-6)

    def test_returns_just_the_crop_and_observed_digits(self):
        mark = ("37", (170, 130, 218, 160), False, "37")
        with patch("street_frame.find_facade_numbers", side_effect=[[mark], [], []]):
            reading = read_frame_pixels(self.photo, self.street)
        self.assertEqual(set(reading), {"status", "number", "literal", "detail", "center", "box"})
        self.assertEqual((reading["status"], reading["number"], reading["literal"]), ("read", "37", "37"))
        self.assertAlmostEqual(reading["center"][0], 194 / 1000)
        self.assertAlmostEqual(reading["center"][1], 145 / 750)
        with Image.open(BytesIO(base64.b64decode(reading["detail"].split(",")[1]))) as detail:
            self.assertLess(detail.width, self.photo.width)
            self.assertLess(detail.height, self.photo.height)

    def test_different_marks_and_separate_copies_of_the_same_number_are_ambiguous(self):
        for other in ("37", "39"):
            with self.subTest(other=other), patch("street_frame.find_facade_numbers", return_value=[
                ("37", (170, 130, 218, 160), False, "37"), (other, (550, 130, 598, 160), False, other),
            ]):
                self.assertEqual(read_frame_pixels(self.photo, self.street), {"status": "ambiguous"})

    def test_no_reading_or_truncated_marks_produce_no_evidence(self):
        for marks in ([], [("7", (0, 130, 18, 160), False, "7")]):
            with self.subTest(marks=marks), patch("street_frame.find_facade_numbers", return_value=marks):
                self.assertEqual(read_frame_pixels(self.photo, self.street), {"status": "unreadable"})

    def test_color_reread_recovers_weak_grayscale_but_vetoes_conflicting_readings(self):
        box = [(20, 30), (60, 30), (60, 54), (20, 54)]
        for gray_number, gray_score, accepted in (("7", .5, True), ("39", .99, False)):
            with self.subTest(score=gray_score), patch("local_house_ocr._read_text", side_effect=[
                SimpleNamespace(txts=[gray_number], scores=[gray_score]), SimpleNamespace(txts=["37"], scores=[.99]),
            ]):
                reading = read_line(self.photo, [("37", .98, box)], 0, self.street, check_color_detail=True)
                self.assertEqual(bool(reading), accepted)
