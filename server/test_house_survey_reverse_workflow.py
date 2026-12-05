import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from house_survey import SurveyService
from house_survey_fixture import coords, outline, rectangle
from house_survey_http import get, post
from house_survey_report import reflection_panel
from house_survey_store import SurveyStore, encode


class ReverseWorkflowTest(unittest.TestCase):
    def test_reflection_links_only_its_original_and_matching_comparison(self):
        house = {"shots": [
            {"attempt": 1, "sha256": "success", "filename": "clear.jpg"},
            {"attempt": 2, "sha256": "another-photo", "filename": "unrelated.jpg"},
        ], "cameraReflection": {"technique": "放大门柱", "evidenceAttempt": 1, "evidenceDigest": "success",
                                "contrastAttempt": 2, "contrastDigest": "previous-photo"}}
        panel = reflection_panel(house)
        self.assertIn("clear.jpg", panel)
        self.assertNotIn("unrelated.jpg", panel)
        house["cameraReflection"]["evidenceDigest"] = "withdrawn-photo"
        self.assertEqual(reflection_panel(house), "")

    def test_request_survives_restart_and_regenerates_reports_for_same_selection(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            db = SurveyStore(root / "survey.sqlite", root / "evidence")
            homes = [outline(i, 9 * (i - 1)) for i in range(1, 5)]
            run = db.create("initial", "google", rectangle(-6, 4, 34, 25), coords(0, 4),
                            plan=(homes, [], []))
            records = [{"plate": "68", "ownershipVerified": True}, {"prediction": {"plate": "66"}},
                       {"prediction": {"plate": "64"}}, {"plate": "62", "ownershipVerified": True}]
            with db.write() as conn:
                conn.execute("UPDATE survey_runs SET state='completed', phase='complete', read_round=3")
                for home, record in zip(homes, records, strict=True):
                    conn.execute("UPDATE survey_houses SET capture_done=1,read_done=1,result=? WHERE id=?",
                                 (encode(record), home["id"]))
            path = f"/api/surveys/{run}"
            request = {"requestId": "repeatable-survey-request"}
            service = SurveyService(db)
            with patch("house_survey_http.survey_service", return_value=service), \
                 patch("house_survey.require_live_mode"), patch("house_survey.GoogleSurvey.check_access"):
                queued = post(path + "/verify-predictions", request)
                self.assertEqual(queued["predictionVerification"]["total"], 2)
                self.assertEqual(post(path + "/verify-predictions", request)["predictionVerification"]["id"],
                                 queued["predictionVerification"]["id"])
            reopened = SurveyStore(db.path, db.evidence)
            service = SurveyService(reopened, providers=lambda source: lambda dispatch: object())
            with patch("house_survey_reverse.reverse_step", return_value=({"reason": "occluded"}, None, True)), \
                 patch("house_survey.demo_enabled", return_value=False), \
                 patch("house_survey_http.survey_service", return_value=service):
                for _ in range(5):
                    if not service.step():
                        break
                completed = get(path, "")
            self.assertEqual((completed["state"], completed["predictionVerification"]["unverified"]), ("completed", 2))
            self.assertEqual(completed["selection"], queued["selection"])
            self.assertEqual([h["effective"]["plate"] for h in completed["houses"]], ["68", None, None, "62"])
            for house in completed["houses"][1:3]:
                check = house["predictionVerification"]
                self.assertEqual(check["expected"], house["result"]["prediction"]["plate"])
                report = (db.evidence / run / "houses" / f"{house['id']}.html").read_text()
                self.assertIn("Still unverified", report)
                self.assertIn("Entrance or plate obstructed", report)
