"""Checkpointed survey photos stay reviewable while automatic investigation is paused."""
import json
import math
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from shapely.geometry import LineString, MultiLineString, Point, box, mapping
from PIL import Image

from google_survey_jobs import (
    captured_photos, current_photo_review_location, photo_review_location, road_for, selection_photo, selection_photo_angle_preview,
    selection_photo_batch, selection_photo_feedback, selection_photo_retake, selection_photo_step,
    selection_photos,
)
from alamat_codes import ClaimConflict
from house_number_vision import VisionError
from map_address_registry import list_map_addresses, revoke_photo_review_entrance, save_map_entrance, saved_map_entrance
from survey_ledger import Ledger


class SelectionPhotoTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Ledger(Path(tmp.name) / "work.sqlite3", Path(tmp.name) / "registry.sqlite3")
        self.polygon = box(101.93, 2.76, 101.931, 2.761)
        spec = {"kind": "selection", "street": "Jalan Desa Temiang 3", "doorFirst": True,
                "polygon": mapping(self.polygon)}
        self.job = self.store.submit(spec)
        pose = {"pano": "fixture", "heading": 178.7, "pitch": -5.8, "fov": 16,
                "point": {"lng": 101.9305, "lat": 2.7605}}
        shot = {"pose": pose, "mode": "first", "read": {"state": "inspected", "digest": "fixture-digest",
                                                        "marks": [{"literal": "68"}]}}
        with self.store.write() as db:
            db.execute("INSERT INTO segments(job,seq,span,work) VALUES(?,?,?,?)",
                       (self.job, 0, "{}", json.dumps({"shots": {"fixture:178.7:-5.8:16": shot}})))

    def test_overlapping_selection_has_copyable_photo_url(self):
        with patch("google_survey_jobs.ledger", return_value=self.store):
            result = selection_photos(box(101.9302, 2.7602, 101.9312, 2.7612))
            far = selection_photos(box(102.0, 2.8, 102.001, 2.801))
        self.assertEqual(len(result["runs"]), 1)
        photo, = result["runs"][0]["photos"]
        self.assertEqual(photo["readings"], ["68"])
        self.assertIn(f"/alamat/survey-photo/{self.job}/{photo['id']}.html", photo["href"])
        self.assertIn(f"/alamat/survey-photo-batch/{self.job}.html?from=1&count=16",
                      result["runs"][0]["batchHref"])
        self.assertEqual(far["runs"], [])

    def test_batch_metadata_keeps_individual_fixed_urls_and_review_state(self):
        photo, = captured_photos(self.store, self.job)[0]
        with patch("google_survey_jobs.ledger", return_value=self.store):
            selection_photo_feedback({"jobId": self.job, "photoId": photo["id"], "revision": None,
                                      "action": "correct", "literal": None, "note": ""})
            batch = selection_photo_batch({"jobId": self.job})
        self.assertEqual(batch["street"], "Jalan Desa Temiang 3")
        self.assertEqual(batch["photos"][0]["href"], photo["href"])
        self.assertEqual(batch["photos"][0]["feedback"]["action"], "correct")
        self.assertEqual(batch["photos"][0]["feedback"]["literal"], "68")

    def test_read_outside_selected_frontage_remains_a_photo_lead(self):
        with self.store.write() as db:
            task = db.execute("SELECT work FROM segments WHERE job=?", (self.job,)).fetchone()
            work = json.loads(task[0])
            shot = next(iter(work["shots"].values()))
            shot["read"].update(reader="ocr", marks=[], unlocatedMarks=[{"literal": "3"}])
            db.execute("UPDATE segments SET work=? WHERE job=?", (json.dumps(work), self.job))
        with patch("google_survey_jobs.ledger", return_value=self.store):
            photo, = selection_photo_batch({"jobId": self.job})["photos"]
        self.assertEqual(photo["readings"], [])
        self.assertEqual(photo["candidateReadings"], ["3"])
        self.assertEqual(photo["unlocatedReadings"], ["3"])
        self.assertEqual(photo["candidateSource"], "ocr")

    def test_batch_deduplicates_old_frames_and_identical_retakes_within_this_batch(self):
        spec = json.loads(self.store.get(self.job)["spec"])
        latest = self.store.submit({**spec, "retryFrom": self.job})
        with self.store.write() as db:
            db.execute("INSERT INTO segments SELECT ?,seq,span,work,result FROM segments WHERE job=?", (latest, self.job))
        pics, refs = captured_photos(self.store, latest)
        original = pics[0]["id"]
        pose = refs[original]["pose"]
        new = self.store.save_photo_retake(latest, original, pose, "new-digest", {"marks": []})
        self.store.save_photo_retake(latest, new, pose, "new-digest", {"marks": []})
        with patch("google_survey_jobs.ledger", return_value=self.store):
            prior = selection_photo_batch({"jobId": self.job})["photos"]
            new_batch = selection_photo_batch({"jobId": latest})["photos"]
        self.assertEqual([p["repeatedImage"] for p in prior], [False])
        self.assertEqual([p["repeatedImage"] for p in new_batch], [True, False, True])

    def test_redrawn_area_keeps_older_local_photos_after_many_unrelated_or_cold_surveys(self):
        spec = json.loads(self.store.get(self.job)["spec"])
        cold = self.store.submit({**spec, "cold": True})
        with self.store.write() as db:
            db.execute("INSERT INTO segments SELECT ?,seq,span,work,result FROM segments WHERE job=?", (cold, self.job))
        for i in range(42):
            self.store.submit({**spec, "polygon": mapping(box(102 + i * .01, 3, 102.005 + i * .01, 3.005))})
        with patch("google_survey_jobs.ledger", return_value=self.store):
            runs = selection_photos(self.polygon)["runs"]
        self.assertEqual([run["jobId"] for run in runs], [self.job])

    def test_unlocated_registry_review_uses_the_same_fixed_url_as_the_photo_and_excludes_cold(self):
        from google_survey_jobs import operator_reviewed_plates
        spec = json.loads(self.store.get(self.job)["spec"])
        cold = self.store.submit({**spec, "cold": True})
        with self.store.write() as db:
            db.execute("INSERT INTO segments SELECT ?,seq,span,work,result FROM segments WHERE job=?", (cold, self.job))
        path = Path(self.store.namespace)
        with (patch("google_survey_jobs.ledger_path", return_value=self.store.path),
              patch.dict("os.environ", {"ALAMAT_ADDRESS_PORT": "8188"})):
            for job in (self.job, cold):
                photos, references = captured_photos(self.store, job, records=[])
                self.store.save_photo_feedback(job, photos[0]["id"], None, "correct", "68", "")
                if job == cold:
                    self.assertIsNone(photo_review_location(self.store, job, photos[0]["id"], "68", references))
            plate, = operator_reviewed_plates(path, [], {"postcode": "70200", "locality": "Taman Desa Temiang"})
            original = captured_photos(self.store, self.job, records=[])[0][0]
            self.assertEqual(plate["reviewHref"], original["href"])
            self.assertTrue(plate["reviewHref"].startswith("http://127.0.0.1:8188/alamat/survey-photo/"))

    def test_new_batch_orders_each_wide_before_its_optional_detail(self):
        with self.store.write() as db:
            spec = json.loads(db.execute("SELECT spec FROM jobs WHERE id=?", (self.job,)).fetchone()[0])
            spec["doorRevision"] = 14
            db.execute("UPDATE jobs SET spec=? WHERE id=?", (json.dumps(spec), self.job))
            row = db.execute("SELECT work FROM segments WHERE job=?", (self.job,)).fetchone()
            work = json.loads(row[0])
            base = next(iter(work["shots"].values()))
            work["shots"] = {
                "detail-key": {**base, "id": 0, "mode": "detail", "viewRole": "detail",
                               "pose": {**base["pose"], "fov": 16}},
                "wide-key": {**base, "id": 0, "mode": "first", "viewRole": "wide",
                             "doorVisible": True, "pose": {**base["pose"], "fov": 48}},
                "alternate-detail-key": {**base, "id": 0, "mode": "detail", "sourceMode": "alternate",
                                         "viewRole": "detail", "pose": {**base["pose"], "fov": 24}},
                "alternate-wide-key": {**base, "id": 0, "mode": "alternate", "sourceMode": "alternate",
                                       "viewRole": "wide_retry", "doorVisible": True,
                                       "pose": {**base["pose"], "fov": 48}},
            }
            db.execute("UPDATE segments SET work=? WHERE job=?", (json.dumps(work), self.job))
        photos, _ = captured_photos(self.store, self.job)
        self.assertEqual([photo["viewRole"] for photo in photos], ["wide", "detail", "wide_retry", "detail"])
        self.assertEqual([photo["fov"] for photo in photos], [48, 16, 48, 24])

    def test_explicit_photo_open_works_while_automatic_survey_is_held(self):
        photo, = captured_photos(self.store, self.job)[0]
        self.store.hold(True)

        def fake_preview(client, ref):
            client.reserve("static")
            self.assertEqual(ref["digest"], "fixture-digest")
            return {"image": "data:image/jpeg;base64,ZmFrZQ=="}

        with (patch("google_survey_jobs.ledger", return_value=self.store),
              patch("google_survey_jobs.google_key", return_value="fixture"),
              patch("google_survey_jobs.evidence_preview", side_effect=fake_preview)):
            result = selection_photo({"jobId": self.job, "photoId": photo["id"]})
            missing = selection_photo({"jobId": self.job, "photoId": "0" * 20})
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["photo"]["readings"], ["68"])
        self.assertEqual(missing["status"], "unavailable")
        self.assertEqual(self.store.stats(self.job)[0]["preview"], 1)

    def test_photo_feedback_persists_and_reopens_with_fixed_url(self):
        photo, = captured_photos(self.store, self.job)[0]
        payload = {"jobId": self.job, "photoId": photo["id"], "revision": None,
                   "action": "other", "literal": None, "note": "镜头向左 15°，拍整排大门"}
        with (patch("google_survey_jobs.ledger", return_value=self.store),
              patch("google_survey_jobs.google_key", return_value="")):
            saved = selection_photo_feedback(payload)
            stale = selection_photo_feedback(payload)
            photo_after, = captured_photos(self.store, self.job)[0]
            reopened = selection_photo(payload)
        self.assertEqual(saved["status"], "saved")
        self.assertEqual(stale["status"], "stale")
        self.assertEqual(photo_after["feedback"]["note"], payload["note"])
        self.assertEqual(reopened["photo"]["feedback"]["revision"], saved["revision"])
        self.assertEqual(reopened["photo"]["href"], photo["href"])
        self.assertNotIn("preview", self.store.stats(self.job)[0])

    def test_street_view_missing_is_stored_as_inference_only_evidence(self):
        photo, = captured_photos(self.store, self.job)[0]
        payload = {"jobId": self.job, "photoId": photo["id"], "revision": None,
                   "action": "streetview_missing", "literal": None, "note": ""}
        with patch("google_survey_jobs.ledger", return_value=self.store):
            saved = selection_photo_feedback(payload)
        after, = captured_photos(self.store, self.job)[0]
        self.assertEqual(saved["status"], "saved")
        self.assertIn("只能作为推测", saved["note"])
        self.assertEqual(after["evidenceStatus"], "inferred_only")
        self.assertEqual(after["feedback"]["action"], "streetview_missing")

    def test_user_retake_creates_reviewable_photo_and_reuses_same_frame(self):
        parent, = captured_photos(self.store, self.job)[0]
        camera = {"heading": 181.7, "pitch": -4.8, "fov": 20}
        self.store.hold(True)

        def fake_client(reserve):
            class Client:
                def image(self, pose):
                    reserve("static")
                    return Image.new("RGB", (640, 640), "white"), "retake-digest"
            return Client()

        reading = {"state": "inspected", "digest": "retake-digest", "door": [1, 2, 3, 4],
                   "marks": [{"literal": "68"}], "focus": [], "gates": []}
        payload = {"jobId": self.job, "photoId": parent["id"], "camera": camera}
        with (patch("google_survey_jobs.ledger", return_value=self.store),
              patch("google_survey_jobs.google_key", return_value="fixture"),
              patch.dict("os.environ", {"OPENAI_API_KEY": "fixture"}),
              patch("google_survey_jobs.StreetClient", side_effect=fake_client),
              patch("google_survey_jobs.ocr_plates", return_value=(None, [])),
              patch("google_survey_jobs.vision_reading", return_value=reading) as vision,
              patch("google_survey_jobs.jpeg_image", return_value="data:image/jpeg;base64,ZmFrZQ==")):
            first = selection_photo_retake(payload)
            repeat = selection_photo_retake(payload)
            with patch("google_survey_jobs.StreetClient") as changed_provider:
                changed_provider.return_value.image.side_effect = AssertionError("must reuse the captured review frame")
                reopened = selection_photo({"jobId": self.job, "photoId": first["photo"]["id"]})
        self.assertEqual(first["status"], "saved")
        self.assertEqual((reopened["status"], reopened["image"]), ("available", first["image"]))
        self.assertEqual(first["href"], repeat["href"])
        self.assertEqual(vision.call_count, 1)
        self.assertEqual(first["analysis"], {"innerDoorVisible": True, "readings": ["68"], "verified": False})
        self.assertEqual(first["photo"]["parentPhoto"], parent["id"])
        self.assertEqual([p["viewRole"] for p in captured_photos(self.store, self.job)[0]], [None, "retake"])
        self.assertEqual(self.store.stats(self.job)[0]["preview"], 2)
        self.store.reserve_manual_vision(self.job)
        self.assertEqual(self.store.stats(self.job)[0]["vision"], 1)

    def test_changed_image_review_has_its_own_feedback_url_without_increasing_capture_yield(self):
        with self.store.write() as db:
            work = json.loads(db.execute("SELECT work FROM segments WHERE job=?", (self.job,)).fetchone()[0])
            next(iter(work["shots"].values()))["read"]["marks"][0]["box"] = [300, 320, 343, 345]
            db.execute("UPDATE segments SET work=? WHERE job=?", (json.dumps(work), self.job))
        parent, = captured_photos(self.store, self.job)[0]
        camera = {k: parent[k] for k in ("heading", "pitch", "fov")}
        payload = {"jobId": self.job, "photoId": parent["id"], "camera": camera, "forFeedback": True}
        client = Mock()
        image = Image.new("RGB", (640, 640), "white")
        client.image.return_value = image, "current-rendition"
        read = {"reader":"openai", "marks": [], "digest":"current-rendition"}
        with (patch("google_survey_jobs.ledger", return_value=self.store),
              patch("google_survey_jobs.google_key", return_value="fixture"),
              patch.dict(os.environ, {"OPENAI_API_KEY":"fixture"}),
              patch("google_survey_jobs.StreetClient", return_value=client),
              patch("google_survey_jobs.ocr_plates", return_value=(None, [])),
              patch("google_survey_jobs.focused_ocr", return_value=None) as focused,
              patch("google_survey_jobs.vision_reading", return_value=read) as vision):
            saved = selection_photo_retake(payload)["photo"]
            self.assertEqual((saved["viewRole"], saved["index"], saved["readings"]), ("review", parent["index"], []))
            focused.return_value = ("60", (302, 320, 341, 345))
            repeat = selection_photo_retake({**payload, "photoId": saved["id"]})
            self.assertEqual(repeat["href"], saved["href"])
            self.assertEqual(repeat["photo"]["candidateReadings"], ["60"])
            focused.assert_called_with(image, (300, 320, 343, 345), "Jalan Desa Temiang 3", inscription=True)
            self.assertEqual(vision.call_count, 1)
            selection_photo_feedback({"jobId": self.job, "photoId": saved["id"], "revision": None,
                                      "action":"unreadable", "literal":None, "note":""})
            field_photo, = selection_photo_batch({"jobId": self.job})["photos"]
            self.assertEqual(field_photo["reviewPhoto"]["href"], saved["href"])
            self.assertEqual(field_photo["reviewFeedbackPhoto"]["feedback"]["action"], "unreadable")
            self.assertEqual(field_photo["feedback"]["action"], "pending")
            self.assertEqual(field_photo["readings"], ["68"])
            client.image.return_value = image, "fixture-digest"
            self.assertEqual(selection_photo_retake(payload)["href"], parent["href"])
            with self.assertRaises(ValueError):
                selection_photo_retake({**payload, "camera": {**camera, "fov": 32}})

    def test_visible_ocr_68_remains_a_candidate_when_model_cannot_assign_its_gate(self):
        parent, = captured_photos(self.store, self.job)[0]

        def fake_client(reserve):
            class Client:
                def image(self, _pose):
                    reserve("static")
                    return Image.new("RGB", (640, 640), "white"), "ocr-68-digest"
            return Client()

        reading = {"state": "inspected", "digest": "ocr-68-digest", "door": [450, 330, 530, 495],
                   "marks": [], "focus": [{"box": [208, 391, 237, 411], "reason": "unreadable"}],
                   "reader": "openai"}
        with (patch("google_survey_jobs.ledger", return_value=self.store),
              patch("google_survey_jobs.google_key", return_value="fixture"),
              patch.dict("os.environ", {"OPENAI_API_KEY": "fixture"}),
              patch("google_survey_jobs.StreetClient", side_effect=fake_client),
              patch("google_survey_jobs.ocr_plates", return_value=(("68", (208, 391, 237, 411)),
                                                                   [(208, 391, 237, 411)])),
              patch("google_survey_jobs.vision_reading", return_value=reading),
              patch("google_survey_jobs.jpeg_image", return_value="data:image/jpeg;base64,ZmFrZQ==")):
            result = selection_photo_retake({"jobId": self.job, "photoId": parent["id"],
                                             "camera": {"heading": 180, "pitch": -5.8, "fov": 32}})
            candidate = result["photo"]
            confirmed = selection_photo_feedback({"jobId": self.job, "photoId": candidate["id"],
                                                   "revision": None, "action": "correct",
                                                   "literal": None, "note": "门柱的68属于这户"})
        self.assertEqual(candidate["readings"], [])
        self.assertEqual(candidate["candidateReadings"], ["68"])
        self.assertEqual(candidate["candidateSource"], "ocr")
        self.assertEqual(confirmed["literal"], "68")
        self.assertEqual(captured_photos(self.store, self.job)[0][-1]["feedback"]["action"], "correct")

    def test_failed_vision_on_retake_preserves_the_original_ocr_candidate_and_its_fixed_url(self):
        parent, = captured_photos(self.store, self.job)[0]
        client = Mock()
        client.image.return_value = (Image.new("RGB", (640, 640)), "retake-with-ocr")
        payload = {"jobId": self.job, "photoId": parent["id"], "camera": {"heading": 180, "pitch": -6, "fov": 32}}
        with (patch("google_survey_jobs.ledger", return_value=self.store),
              patch("google_survey_jobs.google_key", return_value="fixture"),
              patch.dict(os.environ, {"OPENAI_API_KEY": "fixture"}),
              patch("google_survey_jobs.StreetClient", return_value=client),
              patch("google_survey_jobs.ocr_plates", return_value=(("68", [208, 391, 237, 411]), [])),
              patch("google_survey_jobs.vision_reading", side_effect=VisionError("fixture")) as vision):
            first = selection_photo_retake(payload)
            repeat = selection_photo_retake(payload)
        self.assertEqual((first["status"], first["href"]), ("saved", repeat["href"]))
        self.assertEqual((first["photo"]["readings"], first["photo"]["candidateReadings"]), ([], ["68"]))
        self.assertEqual((first["photo"]["visionStatus"], first["photo"]["candidateSource"]), ("failed", "ocr"))
        self.assertIsNone(first["analysis"]["innerDoorVisible"])
        self.assertEqual(vision.call_count, 1)

    def test_zoomed_fixed_plaque_reread_recovers_new_and_saved_retakes_without_assigning_house(self):
        parent, = captured_photos(self.store, self.job)[0]
        camera = {"heading": 180, "pitch": -5.8, "fov": 8}
        payload = {"jobId": self.job, "photoId": parent["id"], "camera": camera}
        client = Mock()
        client.image.return_value = (Image.new("RGB", (640, 640)), "closeup-pixels")
        reading = {"state": "inspected", "digest": "closeup-pixels", "reader": "openai", "marks": [],
                   "focus": [{"box": [217, 317, 304, 360], "reason": "unreadable"}]}
        with (patch("google_survey_jobs.ledger", return_value=self.store),
              patch("google_survey_jobs.google_key", return_value="fixture"),
              patch.dict(os.environ, {"OPENAI_API_KEY": "fixture"}),
              patch("google_survey_jobs.StreetClient", return_value=client),
              patch("google_survey_jobs.ocr_plates", return_value=(None, [])),
              patch("google_survey_jobs.vision_reading", side_effect=lambda *args: dict(reading)) as vision,
              patch("google_selection_reader.find_closeup_plate") as closeup):
            closeup.return_value = ("14/J3", [299, 315, 410, 368])
            saved = selection_photo_retake(payload)["photo"]
            self.assertEqual(saved["candidateReadings"], [])
            closeup.return_value = ("14/J3", [262, 300, 373, 355])
            recovered = selection_photo_retake({**payload, "photoId": saved["id"], "forFeedback": True})["photo"]
            self.assertEqual((recovered["href"], recovered["candidateReadings"]), (saved["href"], ["14/J3"]))
            self.assertEqual((recovered["readings"], recovered["registeredAddressId"]), ([], None))
            self.assertEqual(recovered["feedback"]["action"], "pending")
            self.assertEqual(selection_photo_retake(payload)["photo"]["candidateReadings"], ["14/J3"])
            self.assertEqual((vision.call_count, closeup.call_count), (1, 2))
            new = selection_photo_retake({**payload, "camera": {**camera, "fov": 10}})["photo"]
            self.assertEqual((new["candidateReadings"], new["candidateSource"]), (["14/J3"], "ocr"))
            wide = selection_photo_retake({**payload, "camera": {**camera, "fov": 56}})["photo"]
            self.assertEqual(wide["candidateReadings"], [])
            self.assertEqual(closeup.call_count, 3)

    def test_confirmed_photo_places_unique_house_and_can_withdraw_its_pin(self):
        parent, = captured_photos(self.store, self.job)[0]
        pose = {"pano": "fixture", "point": {"lng": 101.9305, "lat": 2.7605},
                "heading": 180, "pitch": -5.8, "fov": 32}
        retake = self.store.save_photo_retake(self.job, parent["id"], pose, "review-digest", {
            "state": "inspected", "digest": "review-digest", "marks": [],
            "visualCandidates": [{"literal": "68/J3", "rawLiteral": "68/3", "number": "68",
                                  "box": [310, 375, 330, 405]}],
        })

        class Route:
            boundary = box(101.93, 2.76, 101.931, 2.761)

            @staticmethod
            def project(lng, lat):
                return (lng - 101.93) * 111320, (lat - 2.76) * 111320

            @staticmethod
            def point(camera):
                return Point(*Route.project(camera["point"]["lng"], camera["point"]["lat"]))

            @staticmethod
            def coordinate(point):
                return {"lng": 101.93 + point.x / 111320, "lat": 2.76 + point.y / 111320}

            road = MultiLineString([LineString([((101.9304 - 101.93) * 111320,
                                                (2.7605 - 2.76) * 111320),
                                               ((101.9306 - 101.93) * 111320,
                                                (2.7605 - 2.76) * 111320)])])

        selected = {"frontage": {"status": "matched", "name": "Jalan Desa Temiang 3"},
                    "sightlineObstructions": [],
                    "footprints": [{"id": "house-68", "countBasis": "visible_walls", "geometry": mapping(box(
                        101.93045, 2.76024, 101.93055, 2.76038))}]}
        with (patch("google_survey_jobs.ledger", return_value=self.store),
              patch("google_survey_jobs.road_for", return_value=Route()),
              patch("map_range.satellite_selection", return_value=selected),
              patch("google_survey_jobs.save_map_entrance", return_value={"status": "saved", "addressId": "saved-68"}) as save,
              patch("google_survey_jobs.revoke_photo_review_entrance", return_value=1) as revoke):
            confirmed = selection_photo_feedback({"jobId": self.job, "photoId": retake,
                                                   "revision": None, "action": "correct", "literal": None, "note": ""})
            withdrawn = selection_photo_feedback({"jobId": self.job, "photoId": retake,
                                                   "revision": confirmed["revision"], "action": "pending",
                                                   "literal": None, "note": ""})
        self.assertEqual(confirmed["registry"]["status"], "registered")
        self.assertEqual(confirmed["registry"]["candidateId"], "house-68")
        self.assertEqual(confirmed["literal"], "68/3")
        self.assertEqual(save.call_args.args[0]["houseNumber"], "68")
        proof = save.call_args.kwargs["survey_proof"]
        self.assertEqual((proof["method"], proof["literal"]), ("operator_photo_feedback", "68/3"))
        self.assertEqual(proof["evidence"][0]["plate"]["bounds"], [310, 375, 330, 405])
        self.assertEqual(withdrawn["registry"], {"status": "withdrawn", "count": 1})
        revoke.assert_called_once()

    def test_house_review_rays_include_unselected_or_undivided_foreground(self):
        area = box(11, 7, 19, 17)
        road = MultiLineString([[(0, 0), (30, 0)]])
        route = SimpleNamespace(road=road, point=lambda shot: Point(shot["point"]["lng"], shot["point"]["lat"]),
                                project=lambda x, y: (x, y), coordinate=lambda p: {"lng": p.x, "lat": p.y})
        street = "Jalan Test 3"
        store = SimpleNamespace(namespace=self.store.namespace, get=lambda _: {
            "spec": json.dumps({"street": street, "kind": "selection", "polygon": mapping(area)})}, tasks=lambda _: [])
        pose = {"pano": "camera", "point": {"lng": 15, "lat": 0}, "heading": 0, "pitch": 0, "fov": 40}
        mark = {"literal": "18/J3", "number": "18", "box": [220, 300, 420, 320]}
        ref = {"pose": pose, "read": {"marks": [], "unlocatedMarks": [mark]}}
        def feature(identity, kind, outline):
            return {"geometry": mapping(outline), "properties": {"kind": kind, "id": identity, "street": street,
                                                                 "countBasis": "visible_walls"}}
        rear = feature("rear", "house", box(12, 10, 18, 16))
        for foreground, expected in [
            (None, "rear"),
            (feature("front", "house", box(14, 4, 16, 8)), None),
            (feature("front", "unresolved", box(14, 4, 16, 8)), None),
            (feature("edge", "house", box(14.57, 4, 14.81, 8)), None),
        ]:
            with self.subTest(foreground=foreground):
                features = [rear, foreground] if foreground else [rear]
                snapshot = ((), ({street: road}, {}, None, area.buffer(40), route.coordinate, {street: features}, [], route.project))
                with (patch("google_survey_jobs.road_for", return_value=route),
                      patch("map_range.inventory", return_value=(None, None, None, box(-50,-50,50,50))),
                      patch("map_range.satellite_snapshot", return_value=snapshot),
                      patch("map_range.apply_reviews", side_effect=lambda fs, versions: (fs, {})),
                      patch("map_range.satellite_selection_frontage", return_value={"status": "matched", "name": street})):
                    result = photo_review_location(store, "job", "photo", "18/J3", {"photo": ref})
                self.assertEqual(result and result["candidateId"], expected)
        for captured, roofs, basis in [
            (area.buffer(40).difference(box(13, 4, 17, 7)), [], "visible_walls"),
            (area.buffer(40), [box(13, 4, 17, 7)], "visible_walls"),
            (area.buffer(40), [], None),
        ]:
            rear["properties"]["countBasis"] = basis
            route.roofs = roofs
            snapshot = ((), ({street: road}, {}, None, captured, route.coordinate, {street: [rear]}, [], route.project))
            with (patch("google_survey_jobs.road_for", return_value=route),
                  patch("map_range.inventory", return_value=(None, None, None, area.buffer(40))),
                  patch("map_range.satellite_snapshot", return_value=snapshot),
                  patch("map_range.apply_reviews", side_effect=lambda fs, versions: (fs, {})),
                  patch("map_range.satellite_selection_frontage", return_value={"status":"matched","name":street})):
                self.assertIsNone(photo_review_location(store, "job", "photo", "18/J3", {"photo": ref}))
        ref["read"]["marks"] = [{**mark, "box": [20, 30, 40, 50]}]
        with patch("google_survey_jobs.road_for", Mock(side_effect=AssertionError("ambiguous optical boxes"))):
            self.assertIsNone(photo_review_location(store, "job", "photo", "18/J3", {"photo": ref}))

    def fixed_registration(self, pano, lng, number="989", *, digest=None, entrance=None):
        pose = {"pano": pano, "heading": 180, "pitch": -6, "fov": 32,
                "point": {"lng": lng, "lat": 2.7610}}
        digest = digest or (pano + "-pixels")
        bounds = [310, 375, 330, 405]
        reading = {"digest": digest, "marks": [{"literal": number, "number": number, "box": bounds}]}
        photo = self.store.save_photo_retake(self.job, "parent", pose, digest, reading)
        review = self.store.save_photo_feedback(self.job, photo, None, "correct", number, "")
        proof = {"jobId": self.job, "photoId": photo, "literal": number, "method": "operator_photo_feedback",
                 "candidateId": "target", "locationMethod": "plate_ray_to_satellite_cell",
                 "evidence": [{"plate": {"pose": pose, "digest": digest, "bounds": bounds}}]}
        entry = {"street": "Jalan Desa Temiang 3", "houseNumber": number,
                 "entrance": entrance or {"lng": 101.934571, "lat": 2.760874},
                 "viewpoint": {k: v for k, v in {**pose, "zoom": 2}.items() if k != "fov"}}
        return entry, proof, review["revision"]

    def test_current_pin_rechecks_fixed_pixels_feedback_and_changes_to_satellite_dividers(self):
        path = Path(self.store.namespace)
        entry, proof, _ = self.fixed_registration("first", 101.93457)
        checked = {"entrance": entry["entrance"], "surveyProof": proof}
        cell = {"candidateId": "target", "entrance": entry["entrance"], "box": [310, 375, 330, 405]}
        with (patch.dict(os.environ, {"ALAMAT_SURVEY_DB": str(self.store.path)}),
              patch("google_survey_jobs.reviewed_plate_cell", return_value=cell) as locate):
            saved = save_map_entrance(entry, path, survey_proof=proof)
            self.assertEqual(list_map_addresses({}, path)["records"][0]["id"], saved["addressId"])
            self.assertEqual(saved_map_entrance({"addressId": saved["addressId"]}, path)["status"], "saved")
            self.assertEqual(locate.call_count, 1)
            other_pose = {**proof["evidence"][0]["plate"]["pose"], "pano": "different"}
            reading = {"marks": [], "digest": "first-pixels"}
            other = self.store.save_photo_retake(self.job, "other-parent", other_pose, "first-pixels", reading)
            self.store.save_photo_feedback(self.job, other, None, "unreadable", None, "")
            self.assertIsNotNone(current_photo_review_location(path, checked, "989"))
            alias = self.store.save_photo_retake(self.job, "other-parent", proof["evidence"][0]["plate"]["pose"],
                                                 "first-pixels", reading)
            negative = self.store.save_photo_feedback(self.job, alias, None, "unreadable", None, "")
            self.assertIsNone(current_photo_review_location(path, checked, "989"))
            self.store.save_photo_feedback(self.job, alias, negative["revision"], "pending", None, "")
            self.assertIsNotNone(current_photo_review_location(path, checked, "989"))
            locate.return_value = None
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE frontage_partitions (id TEXT PRIMARY KEY, data TEXT)")
                db.execute("INSERT INTO frontage_partitions VALUES ('new-divider',?)", (json.dumps({"revision":1}),))
            self.assertEqual(saved_map_entrance({"addressId": saved["addressId"]}, path)["status"], "unavailable")
            evidence = list_map_addresses({"includeReviewed": True}, path)
            self.assertEqual(evidence["records"], [])
            plate, = evidence["reviewedPlates"]
            self.assertEqual((plate["plateText"], plate["photoId"]), ("989", proof["photoId"]))
            self.assertNotIn("entrance", plate)
            self.assertEqual(locate.call_count, 2)

    def test_only_independently_confirmed_photo_can_take_over_a_withdrawn_or_superseded_pin(self):
        path = Path(self.store.namespace)
        entry, first, revision = self.fixed_registration("first", 101.93453)
        _, second, _ = self.fixed_registration("second", 101.93460)
        cell = {"candidateId": "target", "entrance": entry["entrance"], "box": [310, 375, 330, 405]}
        with (patch.dict(os.environ, {"ALAMAT_SURVEY_DB": str(self.store.path)}),
              patch("google_survey_jobs.reviewed_plate_cell", return_value=cell)):
            saved = save_map_entrance(entry, path, survey_proof=first)
            second_entry = {**entry, "viewpoint": {**entry["viewpoint"], "pano": "second",
                                                     "point": second["evidence"][0]["plate"]["pose"]["point"]}}
            backup = save_map_entrance(second_entry, path, survey_proof=second)
            self.assertTrue(backup["photoAttached"])
            photos, _ = captured_photos(self.store, self.job)
            self.assertEqual({p["id"] for p in photos if p["registeredAddressId"] == saved["addressId"]},
                             {first["photoId"], second["photoId"]})
            self.store.save_photo_feedback(self.job, first["photoId"], revision, "pending", None, "")
            self.assertEqual(revoke_photo_review_entrance(path, self.job, first["photoId"]), 0)
            record, = list_map_addresses({}, path)["records"]
            self.assertEqual((record["id"], record["surveyProof"]["photoId"]), (saved["addressId"], second["photoId"]))
            save_map_entrance(entry, path)
            self.assertEqual(revoke_photo_review_entrance(path, self.job, second["photoId"]), 0)
            self.assertNotIn("surveyProof", list_map_addresses({}, path)["records"][0])

    def test_stale_estimates_yield_only_to_distinct_supported_positions(self):
        path = Path(self.store.namespace)
        a, old, _ = self.fixed_registration("old", 101.93453)
        newer = {"lng": 101.93461, "lat": 2.760874}
        b, same_pano, _ = self.fixed_registration("old", 101.93453, digest="rotated", entrance=newer)
        c, independent, _ = self.fixed_registration("other", 101.93462, entrance=newer)
        def locate(street, polygon, pose, bounds, namespace):
            return {"entrance": newer, "candidateId": "target", "box": list(bounds)}
        with (patch.dict(os.environ, {"ALAMAT_SURVEY_DB": str(self.store.path)}),
              patch("google_survey_jobs.reviewed_plate_cell", side_effect=locate)):
            prior = save_map_entrance(a, path, survey_proof=old)
            with self.assertRaises(ClaimConflict):
                save_map_entrance(b, path, survey_proof=same_pano)
            restored = save_map_entrance(c, path, survey_proof=independent)
            self.assertEqual((restored["addressId"], restored["entrance"]), (prior["addressId"], newer))
            record, = list_map_addresses({}, path)["records"]
            self.assertEqual(record["surveyProof"]["photoId"], independent["photoId"])

    def test_two_cameras_can_replace_a_conflicting_stale_address_only_with_original_gate_and_plate(self):
        path = Path(self.store.namespace)
        entry, stale, _ = self.fixed_registration("former", 101.93453, "987")
        new_entry = {**entry, "houseNumber": "989"}
        route = road_for(entry["street"])
        target = route.point({"point": entry["entrance"]})
        proof = {"method": "google_independent_views", "jobId": self.job, "literal": "989", "evidence": []}
        shots = {}
        for i, offset in enumerate((-4, 4)):
            source = Point(target.x + offset, target.y + 12)
            pose = {"pano": f"paired-{i}", "fov": 40, "pitch": 0, "point": route.coordinate(source),
                    "heading": math.degrees(math.atan2(target.x-source.x, target.y-source.y)) % 360}
            bounds = [310, 310, 330, 330]
            plate = {"digest": f"digest-{i}", "pose": pose, "bounds": bounds}
            gate = {"digest": plate["digest"], "pose": pose, "box": [222, 250, 418, 446], "heading": pose["heading"]}
            proof["evidence"].append({"plate": plate, "gate": gate, "literal": "989"})
            shots[f"camera-{i}"] = {"pose": pose, "read": {"digest": plate["digest"], "marks": [
                {"literal": "989", "number": "989", "box": bounds, "gate": gate}]}}
        with self.store.write() as db:
            db.execute("INSERT INTO segments(job,seq,span,work) VALUES(?,1,'{}',?)",
                       (self.job, json.dumps({"shots": shots})))
        with (patch.dict(os.environ, {"ALAMAT_SURVEY_DB": str(self.store.path)}),
              patch("google_survey_jobs.reviewed_plate_cell", return_value=None)):
            former = save_map_entrance(entry, path, survey_proof=stale)["addressId"]
            with self.assertRaises(ClaimConflict):
                save_map_entrance(new_entry, path)
            unproven = {**proof, "evidence": [{k:v for k,v in g.items() if k != "gate"} for g in proof["evidence"]]}
            with self.assertRaises(ClaimConflict):
                save_map_entrance(new_entry, path, survey_proof=unproven)
            saved = save_map_entrance(new_entry, path, survey_proof=proof)
            records = list_map_addresses({"includeReviewed": True}, path)
            self.assertEqual([r["id"] for r in records["records"]], [saved["addressId"]])
            self.assertEqual([r["houseNumber"] for r in records["reviewedPlates"]], ["987"])
            with sqlite3.connect(path) as db:
                self.assertIsNone(db.execute("SELECT verification FROM addresses WHERE id=?", (former,)).fetchone()[0])

    def test_step_uses_next_known_street_view_and_can_then_be_retaken(self):
        parent, = captured_photos(self.store, self.job)[0]
        neighbor = {"pano": "next", "point": {"lng": 101.9305 + 12 / 111000, "lat": 2.7605},
                    "heading": 178.7, "pitch": -5.8, "fov": 16}
        with self.store.write() as db:
            db.execute("INSERT INTO segments(job,seq,span,work) VALUES(?,?,?,?)",
                       (self.job, 1, "{}", json.dumps({"shots": {"neighbor": {"pose": neighbor,
                            "mode": "first", "read": {"digest": "known-digest", "marks": []}}}})))

        class Route:
            road = MultiLineString([LineString([(0, 0), (40, 0)])])

            @staticmethod
            def point(pose):
                return Point((pose["point"]["lng"] - 101.9305) * 111000, 0)

            @staticmethod
            def coordinate(point):
                return {"lng": 101.9305 + point.x / 111000, "lat": 2.7605}

        images = []

        def fake_client(reserve):
            class Client:
                def image(self, pose):
                    reserve("static")
                    images.append(pose)
                    return Image.new("RGB", (640, 640), "white"), f"step-digest-{len(images)}"

                def metadata(self, *_args, **_kwargs):
                    raise AssertionError("A nearby checkpointed panorama should not need metadata")
            return Client()

        camera = {"heading": 180.0, "pitch": -5.8, "fov": 24}
        payload = {"jobId": self.job, "photoId": parent["id"], "direction": "left", "camera": camera}
        with (patch("google_survey_jobs.ledger", return_value=self.store),
              patch("google_survey_jobs.road_for", return_value=Route()),
              patch("google_survey_jobs.google_key", return_value="fixture"),
              patch("google_survey_jobs.StreetClient", side_effect=fake_client),
              patch("google_survey_jobs.remember_evidence_preview"),
              patch("google_survey_jobs.ocr_plates", return_value=(None, [])),
              patch("google_survey_jobs.vision_reading", side_effect=lambda frame, *_: {
                    "state": "inspected", "digest": frame[1], "door": None,
                    "marks": [{"literal": "70"}]}) as vision,
              patch("google_survey_jobs.jpeg_image", return_value="data:image/jpeg;base64,ZmFrZQ=="),
              patch.dict("os.environ", {"OPENAI_API_KEY": "fixture"})):
            moved = selection_photo_step(payload)
            again = selection_photo_step(payload)
            retaken = selection_photo_retake({"jobId": self.job, "photoId": moved["photo"]["id"],
                                              "camera": camera})
        self.assertEqual(moved["status"], "moved")
        self.assertEqual(again["href"], moved["href"])
        self.assertEqual(moved["photo"]["viewRole"], "step")
        self.assertEqual(moved["photo"]["fov"], 48)
        self.assertEqual(moved["photo"]["readings"], [])
        self.assertEqual(moved["photo"]["parentPhoto"], parent["id"])
        self.assertEqual(retaken["photo"]["viewRole"], "retake")
        self.assertEqual(retaken["photo"]["readings"], ["70"])
        self.assertEqual(vision.call_count, 1)
        self.assertEqual(len(images), 2)  # Repeating the same step reuses its fixed URL without a new photo request.
        self.assertEqual(self.store.stats(self.job)[0].get("metadata", 0), 0)

    def test_step_finds_new_panorama_by_metadata_and_stops_at_road_end(self):
        parent, = captured_photos(self.store, self.job)[0]

        class Route:
            road = MultiLineString([LineString([(0, 0), (40, 0)])])

            @staticmethod
            def point(pose):
                return Point((pose["point"]["lng"] - 101.9305) * 111000, 0)

            @staticmethod
            def coordinate(point):
                return {"lng": 101.9305 + point.x / 111000, "lat": 2.7605}

        calls = []

        def fake_client(reserve):
            class Client:
                def metadata(self, *_args, **_kwargs):
                    reserve("metadata")
                    calls.append("metadata")
                    return {"pano": "fixture" if len(calls) == 1 else "new-pano",
                            "point": {"lng": 101.9305 + (0 if len(calls) == 1 else 12) / 111000,
                                      "lat": 2.7605}}

                def image(self, pose):
                    reserve("static")
                    calls.append("static")
                    return Image.new("RGB", (640, 640), "white"), "new-digest"
            return Client()

        payload = {"jobId": self.job, "photoId": parent["id"], "camera":
                   {"heading": 178.7, "pitch": -5.8, "fov": 16}}
        self.store.hold(True)
        with (patch("google_survey_jobs.ledger", return_value=self.store),
              patch("google_survey_jobs.road_for", return_value=Route()),
              patch("google_survey_jobs.google_key", return_value="fixture"),
              patch("google_survey_jobs.StreetClient", side_effect=fake_client),
              patch("google_survey_jobs.remember_evidence_preview")):
            self.assertEqual(selection_photo_step({**payload, "direction": "right"})["status"], "no_next_view")
            moved = selection_photo_step({**payload, "direction": "left"})
            with self.assertRaises(ValueError):
                selection_photo_step({**payload, "direction": "forward"})
        self.assertEqual(moved["status"], "moved")
        self.assertEqual(moved["photo"]["viewRole"], "step")
        self.assertEqual(moved["photo"]["fov"], 48)
        self.assertEqual(calls, ["metadata", "metadata", "static"])
        self.assertEqual(self.store.stats(self.job)[0]["metadata"], 2)

    def test_changed_street_view_is_labelled_and_does_not_verify_original_read(self):
        photo, = captured_photos(self.store, self.job)[0]
        self.store.hold(True)

        def fake_client(reserve):
            class Client:
                def image(self, pose):
                    reserve("static")
                    return Image.new("RGB", (640, 640), "white"), "changed-digest"
            return Client()

        with (patch("google_survey_jobs.ledger", return_value=self.store),
              patch("google_survey_jobs.google_key", return_value="fixture"),
              patch("google_survey_jobs.StreetClient", side_effect=fake_client),
              patch("google_survey_jobs.evidence_preview", return_value=None),
              patch("google_survey_jobs.jpeg_image", return_value="data:image/jpeg;base64,ZmFrZQ==")):
            result = selection_photo({"jobId": self.job, "photoId": photo["id"]})
        self.assertEqual(result["status"], "view_changed")
        self.assertEqual(result["image"], "data:image/jpeg;base64,ZmFrZQ==")
        self.assertEqual(result["photo"]["readings"], ["68"])
        self.assertEqual(self.store.stats(self.job)[0]["preview"], 1)

    def test_feedback_correction_and_reset_are_validated(self):
        photo, = captured_photos(self.store, self.job)[0]
        payload = {"jobId": self.job, "photoId": photo["id"], "revision": None,
                   "action": "missed", "literal": "wrong", "note": "角度太斜"}
        with patch("google_survey_jobs.ledger", return_value=self.store):
            self.assertEqual(selection_photo_feedback(payload)["status"], "invalid_number")
            saved = selection_photo_feedback({**payload, "literal": "70"})
            reset = selection_photo_feedback({**payload, "revision": saved["revision"],
                                              "action": "pending", "literal": None, "note": ""})
        self.assertEqual(saved["literal"], "70")
        self.assertEqual(reset["status"], "saved")
        self.assertEqual(captured_photos(self.store, self.job)[0][0]["feedback"]["action"], "pending")

    def test_adjusted_view_uses_same_panorama_and_records_manual_preview(self):
        photo, references = captured_photos(self.store, self.job)
        camera = {"heading": 181.7, "pitch": -4.8, "fov": 20}
        self.store.hold(True)
        seen = []

        def fake_client(reserve):
            class Client:
                def image(self, pose):
                    reserve("static")
                    seen.append(pose)
                    return Image.new("RGB", (640, 640), "white"), "changed-digest"
            return Client()

        with (patch("google_survey_jobs.ledger", return_value=self.store),
              patch("google_survey_jobs.google_key", return_value="fixture"),
              patch("google_survey_jobs.StreetClient", side_effect=fake_client),
              patch("google_survey_jobs.jpeg_image", return_value="data:image/jpeg;base64,ZmFrZQ==")):
            result = selection_photo_angle_preview({"jobId": self.job, "photoId": photo[0]["id"], "camera": camera})
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["camera"], camera)
        self.assertEqual(seen[0]["pano"], references[photo[0]["id"]]["pose"]["pano"])
        self.assertEqual(self.store.stats(self.job)[0]["preview"], 1)

    def test_recommended_angle_persists_and_invalid_angles_are_rejected(self):
        photo, = captured_photos(self.store, self.job)[0]
        camera = {"heading": 181.7, "pitch": -4.8, "fov": 20}
        payload = {"jobId": self.job, "photoId": photo["id"], "revision": None,
                   "action": "angle", "literal": None, "note": "这一张更清楚", "camera": camera}
        with patch("google_survey_jobs.ledger", return_value=self.store):
            saved = selection_photo_feedback(payload)
            with self.assertRaises(ValueError):
                selection_photo_feedback({**payload, "camera": {**camera, "heading": 90}})
            with self.assertRaises(ValueError):
                selection_photo_angle_preview({"jobId": self.job, "photoId": photo["id"],
                                               "camera": {**camera, "fov": 120}})
        self.assertEqual(saved["camera"], camera)
        self.assertEqual(captured_photos(self.store, self.job)[0][0]["feedback"]["camera"], camera)
        self.assertNotIn("preview", self.store.stats(self.job)[0])

    def test_existing_feedback_table_is_upgraded_without_losing_reviews(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.sqlite3"
            with sqlite3.connect(path) as db:
                db.execute("""CREATE TABLE survey_photo_feedback (
                    revision INTEGER PRIMARY KEY AUTOINCREMENT, job TEXT NOT NULL, photo TEXT NOT NULL,
                    action TEXT NOT NULL, literal TEXT, note TEXT NOT NULL, reviewed_at REAL NOT NULL)""")
                db.execute("INSERT INTO survey_photo_feedback (job,photo,action,note,reviewed_at) VALUES (?,?,?,?,?)",
                           ("old-job", "old-photo", "other", "往左拍", 1.0))
            upgraded = Ledger(path, Path(tmp) / "registry.sqlite3")
            self.assertEqual(upgraded.photo_feedback("old-job")["old-photo"]["note"], "往左拍")
            self.assertIsNone(upgraded.photo_feedback("old-job")["old-photo"]["camera"])


if __name__ == "__main__":
    unittest.main()
