import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from house_survey_fixture import coords, outline, rectangle
from house_survey_lessons import bootstrap, camera_guidance, reflect_one, settle_uses, sync_house
from house_survey_store import SurveyStore, encode


class CameraReflectionTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.store = SurveyStore(root / "survey.sqlite", root / "archive")
        self.homes = [outline(1, 0), outline(2, 9)]
        self.source, self.other = (h["id"] for h in self.homes)
        self.run = self.store.create("camera-reflection-fixture", "google", rectangle(-7, 4, 38, 25), coords(0, 4),
                                     plan=(self.homes, [], []))
        _, owner = self.store.claim()
        for seq in (1, 2):
            with self.store.write() as db:
                db.execute("UPDATE survey_runs SET phase=? WHERE id=?", ("capture" if seq == 1 else "read", self.run))
            self.store.prepare_shot(self.run, owner, self.source, seq, "gate", {"pano": f"pano{seq}", "fov": 70 / seq})
            self.store.save_photo(self.run, owner, self.source, seq, "jpg", f"frame{seq}".encode())
        with self.store.write() as db:
            db.execute("UPDATE survey_shots SET reading=? WHERE run=? AND seq=1",
                       (encode({"reason": "occluded"}), self.run))
        self.store.finish_reading(self.run, owner, self.source,
            {"reason": "confirmed", "plate": "16B", "box": [1, 2, 40, 55], "attempt": 2, "surface": "gate",
             "captureSource": "native", "model": "fixture", "ownershipVerified": True, "readsAgreed": True}, None,
             crop=b"independent crop", reading={"literal": "16B", "reason": "confirmed"})
        self.store.release(self.run, owner, done=True)
        self.calls = []
        calls = self.calls

        class Vision:
            vision_model = "local-fixture"

            def __init__(self, dispatch):
                self.dispatch = dispatch

            def reflect_capture(self, schema, prompt, original, crop, comparison):
                self.dispatch("camera_reflection")
                calls.append((schema, prompt, [original, crop, comparison]))
                return {"usable": True, "mount": "gatepost", "ownership": "gate_continuity",
                        "obstruction": "vehicle", "technique": "step_sideways"}

        self.providers = lambda _: Vision

    def test_verified_captures_get_debrief_and_transfer_only_visual_methods(self):
        self.assertTrue(reflect_one(self.store, self.providers))
        self.assertEqual(self.calls[0][2], [b"frame2", b"independent crop", b"frame1"])
        self.assertNotIn("16B", self.calls[0][1])
        self.assertFalse(reflect_one(self.store, self.providers))
        with self.store.write() as db:
            bootstrap(db, self.run)
        self.assertFalse(reflect_one(self.store, self.providers))
        self.assertFalse(camera_guidance(self.store, self.run, self.source, "door"))
        guides = camera_guidance(self.store, self.run, self.other, "first_exterior")
        self.assertTrue(guides)
        self.assertNotIn("16B", str(guides))
        self.assertEqual(guides, camera_guidance(self.store, self.run, self.other, "first_exterior"))
        with self.store.write() as db:
            settle_uses(db, self.run, self.other, "unverified", "occluded")
        state = self.store.snapshot(self.run)
        first, second = state["houses"]
        recipe = first["cameraReflection"]
        self.assertEqual((recipe["evidenceAttempt"], recipe["contrastAttempt"], recipe["method"], recipe["usageCount"]),
                         (2, 1, "step_sideways", 1))
        self.assertEqual(second["cameraLessonUses"][0]["outcome"], "unverified")
        self.assertEqual(state["usage"]["camera_reflection"], 1)
        self.store.save_review(self.run, self.source, {"action": "corrected", "literal": "18"}, None)
        self.assertFalse(camera_guidance(self.store, self.run, self.other, "door"))
        first, second = self.store.snapshot(self.run)["houses"]
        self.assertIsNone(first["cameraReflection"])
        self.assertFalse(second["cameraLessonUses"][0]["active"])

    def test_worker_recovers_and_honors_evidence_changes_while_sending(self):
        class Busy:
            def __init__(self, _):
                raise ConnectionError("temporary")

        with self.assertLogs("house_survey_lessons", level="ERROR"):
            self.assertTrue(reflect_one(self.store, lambda _: Busy))
        self.assertEqual(self.store.snapshot(self.run)["houses"][0]["cameraReflectionStatus"], "retry")
        self.assertFalse(reflect_one(self.store, self.providers))
        with self.store.write() as db:
            db.execute("UPDATE survey_camera_reflections SET next_try=0")
        restored = SurveyStore(self.store.path, self.store.evidence)
        original = restored.photo

        def withdraw(*args, **kw):
            restored.save_review(self.run, self.source, {"action": "rejected"}, None)
            return original(*args, **kw)

        with patch.object(restored, "photo", side_effect=withdraw), self.assertLogs("house_survey_lessons"):
            self.assertTrue(reflect_one(restored, self.providers))
        self.assertFalse(self.calls)
        self.assertIsNone(restored.snapshot(self.run)["houses"][0]["cameraReflection"])

    def test_explicit_archive_scope_and_crop_identity(self):
        with self.store.write() as db:
            db.execute("DELETE FROM survey_camera_reflections")
            with patch.dict("os.environ", {"ALAMAT_REFLECT_SURVEY": ""}):
                bootstrap(db)
            self.assertEqual(db.execute("SELECT count(*) FROM survey_camera_reflections").fetchone()[0], 0)
            bootstrap(db, self.run)
            self.assertEqual(db.execute("SELECT count(*) FROM survey_camera_reflections").fetchone()[0], 1)
            db.execute("""UPDATE survey_shots SET reading=json_set(reading,'$.zoom.sourceDigest','bad')
                          WHERE run=? AND seq=2""", (self.run,))
            self.assertIsNone(sync_house(db, self.run, self.source))
        self.assertFalse(reflect_one(self.store, self.providers))
