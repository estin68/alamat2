import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from google_survey_jobs import captured_photo_id
from house_survey_fixture import coords, outline, point, preview, rectangle
from house_survey_google import SurveyError
from house_survey_http import PREVIEW, post
from house_survey_replay import replay_house
from house_survey_store import SurveyStore


class HouseSurveyReplayTest(unittest.TestCase):
    @staticmethod
    def selection():
        fixture = preview()
        return {"selection": fixture["selection"], "start": fixture["start"]}

    def test_corrected_door_and_gate_views_keep_the_reading_unassigned_to_a_map_outline(self):
        slot = "2786ecb1e345025ba25d"
        home = {"id": f"saved-{slot}", "order": 1}
        result = replay_house(home, {"slotId": slot, "street": "Jalan Desa Temiang 3"}, {})
        evidence = result["captureReview"]
        self.assertEqual(evidence["literal"], "68")
        self.assertIsNone(result["confirmedPlate"])
        door, gate = evidence["views"]
        self.assertIn("Front door", door["label"])
        self.assertIn("gate", gate["label"])
        door_params, gate_params = (parse_qs(urlsplit(view["url"]).query) for view in (door, gate))
        self.assertEqual(door_params["pano"], gate_params["pano"])
        self.assertLess(float(door_params["fov"][0]), float(gate_params["fov"][0]))

    def test_replay_uses_archived_poses_and_preserves_candidate_status(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory, "legacy.sqlite3")
            registry = Path(directory, "registry.sqlite3")
            buildings = Path(directory, "open-buildings.geojson")
            buildings.write_text(json.dumps({
                "type": "FeatureCollection", "bbox": [*point(-5, 4), *point(72, 26)],
                "attribution": "Google Research Open Buildings V3 (CC BY 4.0)",
                "features": [{"id": "new-roof", "geometry": rectangle(33, 12, 40, 20),
                              "properties": {"confidence": .95}}],
            }), encoding="utf-8")
            namespace = str(registry.resolve())
            job = "old-job"
            digest = "a" * 64
            pose = {"pano": "saved-pano", "point": coords(0, 0), "heading": 80, "pitch": 4, "fov": 50, "date": "2023-02"}
            photo = captured_photo_id(job, "shot", digest)
            attempt = {"jobId": job, "photoId": photo, "role": "wide", "readings": ["68"]}
            units = [{"slotId": str(index), "street": "Test Street", "rowId": "row", "branch": 0, "side": 1,
                      "station": x, "geometry": outline(index, x)["geometry"], "point": coords(x, 18),
                      "countBasis": "visible_walls", "status": "pending"} for index, x in [(1, 0), (2, 9), (3, 18)]]
            units[0].update(visibility="unassigned", attempts=[attempt, {**attempt, "photoId": "retake"}])
            units[2].update(status="verified", number="16B", photos=[{**attempt, "viewRole": "detail"}])
            with closing(sqlite3.connect(ledger)) as db, db:
                db.executescript("""
                    CREATE TABLE survey_household_revisions (namespace, street, revision, data);
                    CREATE TABLE jobs (id, namespace);
                    CREATE TABLE segments (job, seq, work);
                    CREATE TABLE survey_photo_retakes (job, id, pose);
                """)
                db.execute("INSERT INTO survey_household_revisions VALUES (?,?,?,?)",
                           (namespace, "Test Street", 1, json.dumps({"households": units})))
                db.execute("INSERT INTO jobs VALUES (?,?)", (job, namespace))
                db.execute("INSERT INTO segments VALUES (?,?,?)",
                           (job, 1, json.dumps({"shots": {"shot": {"pose": pose, "read": {"digest": digest}}}})))
                db.execute("INSERT INTO survey_photo_retakes VALUES (?,?,?)", (job, "retake", json.dumps(pose)))

            store = SurveyStore(Path(directory, "survey.sqlite3"), Path(directory, "evidence"))
            with patch.dict(os.environ, {"ALAMAT_HOUSE_SURVEY_DEMO": "1", "ALAMAT_SURVEY_DB": str(ledger)}), \
                    patch("house_survey_http.registry_path", return_value=registry), \
                    patch("house_survey_demo.DEMO_BUILDINGS", buildings), \
                    patch("house_survey_http.survey_service", return_value=SimpleNamespace(store=store)):
                result = post(PREVIEW + "/replay", self.selection())

            self.assertEqual(result["source"], "archive_replay")
            candidate, no_record, verified = result["houses"]
            self.assertEqual((candidate["id"], candidate["order"], candidate["state"], candidate["literal"]),
                             ("saved-1", 1, "unassigned", "68"))
            self.assertIsNone(candidate["confirmedPlate"])
            [camera] = candidate["views"]
            params = parse_qs(urlsplit(camera["url"]).query)
            self.assertEqual((params["pano"], params["heading"], camera["date"]), (["saved-pano"], ["80"], "2023-02"))
            self.assertEqual((no_record["state"], no_record["views"]), ("no_record", []))
            self.assertEqual((verified["state"], verified["literal"]), ("confirmed", "16B"))
            self.assertEqual(verified["confirmedPlate"], "16B")

    def test_manual_review_follows_the_archived_house_across_selections_and_reloads(self):
        replay = PREVIEW + "/replay"
        review = replay + "/review"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ledger = root / "legacy.sqlite3"
            registry = root / "registry.sqlite3"
            other_registry = root / "other.sqlite3"
            store = SurveyStore(root / "survey.sqlite3", root / "evidence")
            service = SimpleNamespace(store=store)
            units = [{"slotId": str(index), "street": "Test Street", "rowId": "row", "branch": 0, "side": 1,
                      "station": x, "geometry": outline(index, x)["geometry"], "point": coords(x, 18),
                      "countBasis": "visible_walls", "status": "pending", "visibility": "unreadable"}
                     for index, x in [(1, 0), (2, 9)]]
            original = json.dumps({"households": units})
            with closing(sqlite3.connect(ledger)) as db, db:
                db.execute("CREATE TABLE survey_household_revisions (namespace, street, revision, data)")
                db.executemany("INSERT INTO survey_household_revisions VALUES (?,?,?,?)",
                               ((str(path.resolve()), "Test Street", 1, original) for path in (registry, other_registry)))

            original_selection = self.selection()
            payload = {**original_selection, "houseId": "saved-1", "status": "confirmed", "literal": " 58 "}
            with (patch.dict(os.environ, {"ALAMAT_HOUSE_SURVEY_DEMO": "1", "ALAMAT_SURVEY_DB": str(ledger)}),
                  patch("house_survey_http.registry_path", return_value=registry) as namespace,
                  patch("house_survey_http.survey_service", return_value=service)):
                house = post(replay, original_selection)["houses"][0]
                self.assertTrue(house["reviewable"])
                self.assertNotIn("review", house)
                response = post(review, payload)
                self.assertEqual(response["confirmedPlate"], "58")
                saved = response["review"]
                self.assertEqual((saved["status"], saved["literal"], saved["note"]), ("confirmed", "58", ""))
                self.assertEqual(post(review, payload)["review"], saved)

                service.store = SurveyStore(root / "survey.sqlite3", root / "evidence")
                reverse = {**original_selection, "start": coords(65, 5)}
                neighbor, house = post(replay, reverse)["houses"]
                self.assertEqual((house["id"], house["order"], house["state"], house["literal"]),
                                 ("saved-1", 2, "unreadable", None))
                self.assertEqual(house["review"], saved)
                self.assertEqual(house["confirmedPlate"], "58")
                self.assertNotIn("review", neighbor)

                for changes, code in [({"status": "issue", "note": " "}, "invalid_review"),
                                      ({"status": "confirmed", "literal": "invalid"}, "invalid_review"),
                                      ({"note": "太" * 501}, "invalid_review"),
                                      ({"houseId": "manual-1"}, "invalid_replay_house"),
                                      ({"selection": rectangle(5, 4, 14, 26), "start": coords(6, 5)}, "unknown_house")]:
                    with self.subTest(changes=changes), self.assertRaises(SurveyError) as error:
                        post(review, {**payload, **changes})
                    self.assertEqual(error.exception.code, code)

                problem = post(review, {**payload, "status": "issue", "literal": None, "note": " 门牌被树遮住。 "})["review"]
                self.assertEqual((problem["status"], problem["literal"], problem["note"]), ("issue", None, "门牌被树遮住。"))
                reviewed = post(replay, original_selection)["houses"][0]
                self.assertEqual(reviewed["review"], problem)
                self.assertIsNone(reviewed["confirmedPlate"])
                observed = post(review, {**payload, "houseId": "saved-2", "literal": " "})["review"]
                self.assertEqual((observed["status"], observed["literal"]), ("confirmed", None))
                cut = [list(point(5, 2)), list(point(5, 28))]
                manual = post(replay, {**original_selection, "dividers": [cut]})["houses"]
                self.assertEqual([(item["id"], item["reviewable"]) for item in manual], [("manual-1", False), ("manual-2", False)])
                namespace.return_value = other_registry
                self.assertNotIn("review", post(replay, original_selection)["houses"][0])

            with closing(sqlite3.connect(ledger)) as db:
                self.assertEqual([row[0] for row in db.execute("SELECT data FROM survey_household_revisions")],
                                 [original, original])

    def test_replay_requires_demo_mode(self):
        with patch.dict(os.environ, {"ALAMAT_HOUSE_SURVEY_DEMO": "0"}):
            for path in (PREVIEW + "/replay", PREVIEW + "/replay/review"):
                with self.subTest(path=path), self.assertRaises(SurveyError) as error:
                    post(path, self.selection())
                self.assertEqual(error.exception.code, "demo_unavailable")
                self.assertEqual(error.exception.status, 409)


if __name__ == "__main__":
    unittest.main()
