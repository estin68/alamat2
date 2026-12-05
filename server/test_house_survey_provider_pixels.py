from io import BytesIO
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

from house_survey_google import GoogleSurvey, SurveyError, open_frame


class StreetViewPixelTest(TestCase):
    def test_rejects_malformed_or_incorrectly_shaped_street_imagery(self):
        with Image.new("RGB", (640, 480)) as photo, BytesIO() as output:
            photo.save(output, "PNG")
            rectangular = output.getvalue()
        for raw in (b"this is not an image", rectangular):
            with self.subTest(size=len(raw)), self.assertRaises(SurveyError) as raised:
                open_frame(raw, native=True)
            self.assertEqual(raised.exception.code, "invalid_image")

    def test_reflection_accepts_the_actual_rectangular_plaque_crop(self):
        provider = GoogleSurvey.__new__(GoogleSurvey)
        pictures = []
        for size in ((1280, 1280), (124, 92), (640, 640)):
            with Image.new("RGB", size) as photo, BytesIO() as data:
                photo.save(data, "PNG")
                pictures.append(data.getvalue())

        def debrief(kind, schema, prompt, full, tokens, *, extra, image_limit):
            self.assertEqual(kind, "camera_reflection")
            self.assertEqual([full.size, *(p.size for p in extra)], [(1280, 1280), (124, 92), (640, 640)])
            return "ok"

        with patch.object(provider, "vision", side_effect=debrief):
            self.assertEqual(provider.reflect_capture({}, "", *pictures), "ok")

    def test_opening_and_plate_use_the_native_image_coordinates(self):
        provider = GoogleSurvey.__new__(GoogleSurvey)
        with Image.new("RGB", (640, 640), "white") as photo, BytesIO() as output:
            photo.save(output, "PNG")
            raw = output.getvalue()
        with patch.object(provider, "vision", side_effect=[
            {"door": [160, 256, 320, 512], "gate": [500, 350, 780, 550], "targetVisible": True, "gateFree": False},
            {"state": "unreadable", "box": [192, 256, 256, 320], "surface": "door", "literal": None},
        ]) as vision:
            openings = provider.openings(raw, "Target porch")
            reading = provider.read(raw, "Target porch")
        self.assertEqual(openings["door"], [250, 400, 500, 800])
        self.assertIsNone(openings["gate"])
        self.assertEqual(reading["box"], [300, 400, 400, 500])
        self.assertTrue(all("native pixels" in call.args[2] for call in vision.call_args_list))

    def test_independent_plate_crop_includes_pixels_just_outside_the_predicted_box(self):
        provider = GoogleSurvey.__new__(GoogleSurvey)
        with Image.new("RGB", (640, 640), "white") as photo, BytesIO() as output:
            photo.paste("black", (185, 260, 190, 316))
            photo.save(output, "PNG")
            raw = output.getvalue()

        def recognize(kind, _schema, _context, photo, _tokens):
            if kind == "plate":
                return {"state": "visible", "box": [192, 256, 256, 320], "surface": "gate", "literal": "68"}
            self.assertEqual(kind, "plate_crop")
            self.assertLess(photo.getextrema()[0][0], 64)
            return {"literal": "68"}

        with (patch.object(provider, "vision", side_effect=recognize),
              patch("house_survey_google.recognize_line_with_score", return_value=(None, 0))):
            result = provider.read(raw, "Target gate")
        self.assertEqual(result["box"], [300, 400, 400, 500])
        self.assertTrue(result["agrees"])
