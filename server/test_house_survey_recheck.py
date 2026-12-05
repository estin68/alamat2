import base64
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from house_survey_fixture import coords, outline, preview
from house_survey_google import SurveyError
from house_survey_http import PREVIEW, RECHECK, post
from house_survey_recheck import check_photo, operator_photo
from house_survey_store import SurveyStore


VISIBLE = {"state": "visible", "literal": "16", "surface": "gate", "box": [192, 128, 288, 192]}


def photo_upload(format="PNG"):
    with Image.new("RGB", (480, 320), "white") as image, BytesIO() as buffer:
        image.save(buffer, format)
        return f"data:image/{format.lower()};base64," + base64.b64encode(buffer.getvalue()).decode()


class RecheckTest(unittest.TestCase):
    def test_needs_crop_agreement_to_report_number(self):
        with Image.new("RGB", (480, 320), "white") as photo, patch.dict(os.environ, {"OPENAI_API_KEY": "test"}):
            for result, crop, belongs, expected in (
                (VISIBLE, "16", None, ("matched", "16")),
                (VISIBLE, "18", None, ("unreadable", None)),
                (VISIBLE, "16", lambda box: False, ("wrong_house", None)),
                ({**VISIBLE, "box": None}, "16", None, ("unreadable", None)),
                ({**VISIBLE, "box": [192, 128, 288, 350]}, "16", None, ("unreadable", None)),
            ):
                with self.subTest(expected=expected), patch("house_survey_recheck.ask_vision", side_effect=[result, {"literal": crop}]) as vision:
                    self.assertEqual(check_photo(photo, "16", "门柱文字", belongs=belongs)[:2], expected)
                    self.assertIn("门柱文字", vision.call_args_list[0].args[4][0]["text"])
                    if vision.call_count > 1:
                        self.assertNotIn("16", vision.call_args_list[1].args[4][0]["text"])
                        self.assertNotIn("门柱文字", vision.call_args_list[1].args[4][0]["text"])
            for hint, state in (("17", "different"), (None, "found")):
                with patch("house_survey_recheck.ask_vision", side_effect=[VISIBLE, {"literal": "16"}]):
                    self.assertEqual(check_photo(photo, hint, "")[:2], (state, "16"))

    def test_only_bounded_supported_photo_uploads_are_accepted(self):
        for format in ("JPEG", "PNG", "WEBP"):
            with self.subTest(format=format), operator_photo(photo_upload(format)) as uploaded:
                self.assertEqual(uploaded.size, (480, 320))
        for invalid in ("https://example.test/file.png", "data:image/png;base64,", photo_upload().replace("image/png", "image/jpeg")):
            with self.subTest(invalid=invalid[:48]), self.assertRaises(SurveyError):
                operator_photo(invalid)

    def test_recheck_saves_same_house_clue_without_changing_operator_status(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ledger, registry = root / "legacy.sqlite3", root / "registry.sqlite3"
            store = SurveyStore(root / "survey.sqlite3", root / "evidence")
            unit = {"slotId": "1", "street": "Test Street", "rowId": "row", "branch": 0, "side": 1,
                    "station": 0, "geometry": outline(1, 0)["geometry"], "point": coords(0, 18),
                    "countBasis": "visible_walls", "status": "pending", "visibility": "unreadable"}
            with closing(sqlite3.connect(ledger)) as db, db:
                db.execute("CREATE TABLE survey_household_revisions (namespace, street, revision, data)")
                db.execute("INSERT INTO survey_household_revisions VALUES (?,?,?,?)",
                           (str(registry.resolve()), unit["street"], 1, json.dumps({"households": [unit]})))
            fixture = preview()
            body = {"selection": fixture["selection"], "start": fixture["start"], "houseId": "saved-1"}
            with (patch.dict(os.environ, {"ALAMAT_HOUSE_SURVEY_DEMO": "1", "ALAMAT_SURVEY_DB": str(ledger),
                                         "ALAMAT_GOOGLE_SURVEY_AUTHORIZED": "0", "OPENAI_API_KEY": "test"}),
                  patch("house_survey_http.registry_path", return_value=registry),
                  patch("house_survey_http.survey_service", return_value=SimpleNamespace(store=store)),
                  patch("house_survey_recheck.ask_vision", side_effect=[VISIBLE, {"literal": "16"}] * 2) as vision):
                with self.assertRaises(SurveyError) as error:
                    post(RECHECK, body)
                self.assertEqual(error.exception.code, "authorization_pending")
                vision.assert_not_called()
                archived = post(PREVIEW + "/replay", body)["houses"][0]
                self.assertNotIn("recheck", archived)
                issue = post(PREVIEW + "/replay/review", {**body, "status": "issue", "literal": "16", "note": "门柱"})["review"]
                result = post(RECHECK, {**body, "image": photo_upload()})["recheck"]
                self.assertEqual((result["state"], result["literal"], result["hint"], result["hintNote"], result["source"]),
                                 ("matched", "16", "16", "门柱", "photo"))
                self.assertEqual(result["box"], [400, 400, 600, 600])
                self.assertRegex(result["imageSha256"], r"^[a-f0-9]{64}$")
                next_result = post(RECHECK, {**body, "literal": "17", "note": "另一边的门柱", "image": photo_upload()})["recheck"]
                self.assertEqual(next_result["state"], "different")
                reloaded = post(PREVIEW + "/replay", body)["houses"][0]
                self.assertEqual((reloaded["state"], reloaded["review"], reloaded["recheck"]),
                                 ("unreadable", issue, next_result))


if __name__ == "__main__":
    unittest.main()
