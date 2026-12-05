import json
import sqlite3
import unittest
from unittest.mock import patch

from google_survey_jobs import captured_photo_id
from house_survey_fixture import coords, rectangle
from house_survey_replay_candidates import recovered_replay_candidates


class RecoveredReplayCandidateTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE jobs (id, namespace, spec);
            CREATE TABLE segments (job, seq, work);
            CREATE TABLE survey_photo_feedback (job, photo, revision, action, literal);
        """)
        self.street = "Test Street"
        self.job = "archived-job"
        self.key = "archived-shot"
        self.digest = "a" * 64
        self.photo = captured_photo_id(self.job, self.key, self.digest)
        self.namespace = "archive-a"
        self.pose = {"pano": "saved-pano", "point": coords(0, 0), "heading": 150, "pitch": -5, "fov": 16, "date": "2025-03"}
        self.number_box = [39, 240, 97, 279]
        self.house = {"slotId": "verified-slot", "street": self.street, "geometry": rectangle(2, 4, 9, 13)}
        self.reference = {"jobId": self.job, "photoId": self.photo, "street": self.street,
                          "literal": "58", "box": self.number_box}
        self.mark = {"literal": "58", "box": self.number_box, "reader": "openai", "displayPoint": coords(5, 8)}
        self.db.execute("INSERT INTO jobs VALUES (?,?,?)",
                        (self.job, self.namespace, json.dumps({"kind": "selection", "street": self.street})))

    def recover(self, mark, *, namespace=None, pose=None):
        shot = {"pose": self.pose if pose is None else pose, "read": {"digest": self.digest, "marks": [mark]}}
        self.db.execute("DELETE FROM segments")
        self.db.execute("INSERT INTO segments VALUES (?,?,?)",
                        (self.job, 0, json.dumps({"shots": {self.key: shot}})))
        with patch("house_survey_replay_candidates.candidate_sources", return_value={self.house["slotId"]: self.reference}):
            return recovered_replay_candidates(self.db, namespace or self.namespace, {"saved-verified-slot": self.house})

    def test_restores_the_archived_mark_and_camera_for_its_saved_slot(self):
        self.assertEqual(self.recover(self.mark), {"saved-verified-slot": {"literal": "58", "pose": self.pose}})

    def test_hides_missing_or_mismatched_archive_evidence(self):
        self.assertEqual(self.recover(self.mark, namespace="archive-b"), {})
        self.assertEqual(self.recover(self.mark, pose={**self.pose, "heading": None}), {})
        self.assertEqual(self.recover({**self.mark, "literal": "8"}), {})
        self.assertEqual(self.recover({**self.mark, "box": [0, 0, 100, 100]}), {})
        self.assertEqual(self.recover({**self.mark, "displayPoint": coords(25, 8)}), {})
        self.reference["photoId"] = "other-photo"
        self.assertEqual(self.recover(self.mark), {})

    def test_hides_an_archived_photo_with_contrary_operator_feedback(self):
        self.db.execute("INSERT INTO survey_photo_feedback VALUES (?,?,?,?,?)",
                        (self.job, self.photo, 1, "correct", "58"))
        self.assertTrue(self.recover(self.mark))
        self.db.execute("INSERT INTO survey_photo_feedback VALUES (?,?,?,?,?)",
                        (self.job, self.photo, 2, "correct", "8"))
        self.assertEqual(self.recover(self.mark), {})
