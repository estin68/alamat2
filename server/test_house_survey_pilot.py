import unittest

from shapely.geometry import box, mapping

from house_survey_pilot import evaluate


class BlindPilotTest(unittest.TestCase):
    def setUp(self):
        self.labels, self.runs = [], {}
        for street in range(3):
            run_id = f"test-{street}"
            sample = {"run": run_id, "street": f"street {street}", "homes": [], "frames": {}}
            run = {"id": run_id, "state": "completed", "source": "google", "houses": [],
                   "selection": mapping(box(101, 2, 102, 3))}
            for index in range(10):
                x, y = 101 + .0001 * index, 2 + .0002 * street
                geom = mapping(box(x, y, x + .00008, y + .0001))
                key, truth = f"house-{index}", f"known-{index}"
                gate = {"lng": x + .00004, "lat": y}
                sample["homes"].append({"id": truth, "geometry": geom, "eligible": True, "plate": f"{index}A",
                                        "gate": gate, "door": None})
                count = 1 if index < 8 else 3
                shots = [{"attempt": n, "sha256": f"{key}-{n}"} for n in range(1, count + 1)]
                read = {"plate": f"{index}A" if index != 9 else None, "attempt": count}
                run["houses"].append({"id": key, "geometry": geom, "shots": shots, "result": read, "entrance": {"gate": gate}})
                labels = {"1": {"sha256": shots[0]["sha256"], "firstHouse": truth}}
                labels.setdefault(str(count), {"sha256": shots[-1]["sha256"]})["plateHouse"] = truth
                sample["frames"][key] = labels
            self.labels.append(sample)
            self.runs[run_id] = run

    def test_third_view_must_add_a_correct_owned_number(self):
        result = evaluate(self.labels, self.runs.__getitem__)
        self.assertTrue(result["accepted"])
        self.assertEqual(result["entrances"]["gate"]["medianErrorMeters"], 0)
        self.assertEqual(result["entrances"]["gate"]["compared"], 30)
        self.assertEqual((result["correctByAttempt"], result["recommendedLimit"]), ([24, 0, 3], 3))
        for run in self.runs.values():
            run["houses"][8]["result"]["plate"] = None
        self.assertEqual(evaluate(self.labels, self.runs.__getitem__)["recommendedLimit"], 2)

    def test_unqualified_samples_cannot_set_the_production_limit(self):
        self.assertIsNone(evaluate(self.labels[:2], self.runs.__getitem__)["recommendedLimit"])
        first = self.labels[0]["frames"]["house-0"]["1"]
        first["plateHouse"] = "known-1"
        report = evaluate(self.labels, self.runs.__getitem__)
        self.assertEqual(report["wrongHouse"], 1)
        self.assertFalse(report["accepted"])
        first["sha256"] = "another-scene"
        with self.assertRaises(ValueError):
            evaluate(self.labels, self.runs.__getitem__)
