import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image
from shapely.geometry import MultiLineString, Point, box

from facade_batch_eval import batch_run_lock, save_run, score_cases, submit_stage


class BatchScoreTests(unittest.TestCase):
    def test_resume_finds_the_remote_job_after_a_failed_local_save(self):
        job = SimpleNamespace(id="batch-accepted", input_file_id="file-prepared")
        client = Mock()
        client.batches.create.return_value = job
        client.batches.list.return_value = [job]
        with TemporaryDirectory() as folder:
            path = Path(folder) / "run.json"
            run = {"holdout": "unchanged", "model": "fixture"}

            def save_until_submitted(path, state):
                if "scan" in state:
                    raise OSError("Disk write failed")
                save_run(path, state)

            with patch("facade_batch_eval.upload_requests", return_value="file-prepared") as upload, \
                    patch("facade_batch_eval.save_run", side_effect=save_until_submitted):
                with self.assertRaises(OSError):
                    submit_stage(client, path, run, "scan", ())
                self.assertEqual(json.loads(path.read_text())["scanInput"], "file-prepared")
            submit_stage(client, path, json.loads(path.read_text()), "scan", ())
            self.assertEqual(json.loads(path.read_text())["scan"], "batch-accepted")
            upload.assert_called_once()
            client.batches.create.assert_called_once()

    def test_same_run_cannot_submit_concurrent_batches(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "run.json"
            with batch_run_lock(path):
                with self.assertRaisesRegex(SystemExit, "Another command"):
                    with batch_run_lock(path):
                        self.fail("A second process would be able to submit another batch")
            with batch_run_lock(path):
                self.assertFalse(path.exists())

    def test_score_uses_localized_crop_and_ignores_a_legitimate_neighbor(self):
        street = "Jalan Desa Temiang 1"
        road = MultiLineString([[(-10, 0), (40, 0)]])
        scopes = {street: ("70200", road, lambda x, y: (x, y),
                           lambda p: {"lng": p.x, "lat": p.y}, [box(-2, 9, 5, 18)])}
        cases = [{"street": street, "houseNumber": label, "entrance": {"lng": x, "lat": 6}, "source": "fixture"}
                 for label, x in (("18A", 0), ("16", 2.5))]
        with TemporaryDirectory() as folder:
            path = Path(folder) / "frame.jpg"
            Image.new("RGB", (500, 400)).save(path)
            frames = {}
            marks = {}
            reads = {}
            for index, (case, x, angle, label) in enumerate([
                (0, -6, 45, "18A"), (0, 6, 315, "18A"), (0, -3.5, 45, "16"), (0, 8.5, 315, "16"),
                (1, -3.5, 45, "16"), (1, 8.5, 315, "16"),
            ]):
                key = str(index)
                frames[key] = (case, path, {"point": Point(x, 0), "heading": angle, "kind": "perspective",
                                         "pitch": 0, "fov": 70}, key)
                marks[key] = {"text": label, "box": [180, 190, 185, 210], "bounds": [180, 160, 320, 240]}
                reads[key] = {"text": label, "surface": "pillar", "box": [480, 450, 520, 550]}
            score = score_cases(cases, frames, scopes, marks, reads)
            self.assertEqual((score["read"], score["correct"], score["wrong"]), (2, 2, 0))

            for key in ["2", "3"]:
                marks[key]["text"] = reads[key]["text"] = "20"
            score = score_cases(cases, frames, scopes, marks, reads)
            self.assertEqual((score["read"], score["correct"], score["wrong"]), (2, 2, 1))

            for key in ["0", "1"]:
                marks[key]["text"] = reads[key]["text"] = "22"
            score = score_cases(cases, frames, scopes, marks, reads)
            self.assertEqual((score["read"], score["correct"], score["wrong"]), (1, 1, 1))
