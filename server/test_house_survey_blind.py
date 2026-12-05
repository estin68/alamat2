import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from house_survey_blind_capture import Road
from house_survey_blind_grade import classify, difference_kind, paired, scored_address
from house_survey_blind_manifest import coverage, freeze_guidance, guidance
from house_survey_blind_trial import next_pose
from house_survey_gate_resolution import paired_plate_reads
from street_view_geometry import make_pose


def result(plate=None, status="unread", reason="hidden"):
    return {
        "plate": plate,
        "status": status,
        "reason": reason,
        "predicted": None,
        "shots": [{"source": "static"}],
        "previews": 2,
    }


class BlindTrialTests(unittest.TestCase):
    def test_ranked_lessons_cannot_transfer_old_plate_answers(self):
        with TemporaryDirectory() as temp:
            database = Path(temp) / "study.db"
            with closing(sqlite3.connect(database)) as db, db:
                db.executescript("""CREATE TABLE survey_camera_reflections(id,run,surface,recipe,updated,status);
                    CREATE TABLE survey_camera_lesson_uses(lesson,outcome);""")
                evidence = {
                    "mount": "gatepost",
                    "ownership": "gate_continuity",
                    "technique": "zoom",
                    "original_literal": "B44",
                }
                db.executemany(
                    "INSERT INTO survey_camera_reflections VALUES(?,?,?,?,?,?)",
                    [
                        (1, "prior", "gate", json.dumps(evidence), 1, "ready"),
                        (2, "prior", "gate", json.dumps(evidence), 2, "ready"),
                        (3, "holdout", "gate", json.dumps(evidence), 4, "ready"),
                        (4, "prior", "gate", json.dumps(evidence), 5, "pending"),
                    ],
                )
                db.execute("INSERT INTO survey_camera_lesson_uses VALUES(1,'confirmed')")
            source = freeze_guidance(database, "prior")
            self.assertEqual([v["id"] for v in source], [1, 2])
            self.assertNotIn("B44", json.dumps(source))
            self.assertEqual([v["id"] for v in guidance(source, "exterior")], [1])
            self.assertEqual(guidance([], "exterior"), [])

    def test_grade_requires_complete_literal_on_the_correct_gate(self):
        truth = {"street": "13", "plate": "B44"}
        self.assertEqual(classify(truth, result("44"), {"relation": "target"}), "wrong_text")
        self.assertEqual(classify(truth, result("B44"), {"relation": "neighbor"}), "wrong_house")
        self.assertEqual(classify(truth, result("B44"), {"relation": "unresolved"}), "ownership_unknown")
        self.assertEqual(classify(truth, result("B44"), {"relation": "target"}), "correct")
        self.assertEqual(
            classify({**truth, "plate": None}, result("B44"), {"relation": "target"}), "unscored_read"
        )
        self.assertEqual(classify(truth, {**result(), "predicted": "B44"}, {}), "prediction_only")

    def test_street_marking_requires_evidence_and_preserves_other_suffixes(self):
        truth = {"street": "13", "plate": "22", "inscription": "J13/22", "streetMarking": "J13"}
        self.assertEqual(scored_address("J13/22", "13", truth), "22")
        self.assertEqual(scored_address("13/22", "13", truth), "13/22")
        self.assertEqual(scored_address("B44-J13", "13"), "B44-J13")
        self.assertEqual(scored_address("16-J1", "13"), "16-J1")

    def test_whole_plate_keeps_street_label_and_house_letters(self):
        first = {"number": "14", "streetMarking": "J/13"}
        second = {"number": "14J/13"}
        self.assertEqual(paired_plate_reads(first, second), ("14", "J13", "14J/13"))
        self.assertEqual(paired_plate_reads(second, first), ("14", "J13", "14J/13"))
        self.assertEqual(paired_plate_reads(second, second), ("14", "J13", "14J/13"))
        self.assertEqual(paired_plate_reads({"number": "17/34"}, {"number": "17/34"}), ("17/34", None, "17/34"))
        self.assertEqual(paired_plate_reads(first, {**second, "streetMarking": "J/12"}), (None, None, None))
        self.assertEqual(paired_plate_reads({"number": "B44"}, {"number": "B44"}),
                         ("B44", None, "B44"))
        self.assertEqual(paired_plate_reads({"number": "16-J1"}, {"number": "16-J1"}),
                         ("16-J1", None, "16-J1"))
        for other in ("14J/12", "144", "14/13", "A14"):
            self.assertEqual(paired_plate_reads(first, {"number": other}), (None, None, None))

    def test_lower_requested_fov_is_honored_at_supported_zoom(self):
        pose = make_pose({"pano": "frozen"}, 0, 0, 70)
        action = {"kind": "native", "region": [485, 480, 510, 510], "fov": 8}
        adjusted = next_pose(action, [], pose, {}, set())
        self.assertIsNotNone(adjusted)
        self.assertEqual(adjusted[0]["fov"], 10)
        self.assertTrue(adjusted[2])
        self.assertEqual(next_pose({"kind": "finish_surface"}, [], pose, {}, set()), None)

    def test_paired_denominator_includes_unread_known_and_excludes_unsealed(self):
        homes = [
            {
                "id": "a",
                "street": "13",
                "truth": {"plate": "18"},
                "arms": {"A": result(), "B": result("18", "correct")},
            },
            {
                "id": "b",
                "street": "13",
                "truth": {"plate": None},
                "arms": {"A": result(), "B": result("9", "unscored_read")},
            },
            {
                "id": "c",
                "street": "13",
                "truth": {"plate": "12"},
                "arms": {"A": result(), "B": result(reason="blurred")},
            },
        ]
        grade = paired(homes)
        self.assertEqual((grade["known"], grade["gates"], grade["groups"]["B"]["correct"]), (2, 3, 1))
        self.assertEqual(grade["bOnly"], ["a"])
        self.assertEqual(difference_kind(homes[2]), "unread_reason")
        self.assertEqual(grade["twoSidedExactP"], 1.0)

    def test_entrances_across_road_do_not_match_same_satellite_outline(self):
        road = Road("13", [[101.0, 3.001], [101.0, 3.0]])

        def ll(s, off):
            p = road.position(s, off)
            return [p["lng"], p["lat"]]

        vertices = [ll(10, 8), ll(23, 8), ll(23, 19), ll(10, 19), ll(10, 8)]
        outline = {
            "frontage": [ll(10, 8), ll(23, 8)],
            "geometry": {"type": "Polygon", "coordinates": [vertices]},
        }
        gates = [
            {"id": key, "station": s, "side": side, "point": road.position(s, off)}
            for key, s, side, off in (("g1", 13, "R", 8), ("g2", 20, "R", 8), ("g3", 14, "L", -8))
        ]
        links = coverage(road, [outline], gates)
        self.assertEqual(links["J13-roof-001"], ["g1", "g2"])


if __name__ == "__main__":
    unittest.main()
