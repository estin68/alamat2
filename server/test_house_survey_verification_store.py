import json
import unittest
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from house_survey_fixture import coords, outline, rectangle
from house_survey_google import SurveyError
from house_survey_store import Interrupted, SurveyStore, encode


class PredictionVerificationStoreTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.store = SurveyStore(root / "survey.sqlite", root / "evidence")
        self.homes = [outline(i, (i - 1) * 9) for i in range(1, 5)]
        self.run = self.store.create("original", "google", rectangle(-7, 4, 38, 25), coords(0, 4),
                                     plan=(self.homes, [], []))
        with self.store.write() as db:
            db.execute("UPDATE survey_runs SET phase='complete',state='completed',read_round=3 WHERE id=?", (self.run,))
            for home, literal in zip(self.homes, ("68", "66", "64", "62")):
                db.execute("""UPDATE survey_houses SET capture_done=1,read_done=1,entrance='{}',result=?
                              WHERE run=? AND id=?""",
                           (encode({"prediction": {"plate": literal, "anchors": []}}), self.run, home["id"]))
        self.store.save_review(self.run, self.homes[0]["id"], {"action": "corrected", "literal": "68"}, None)

    def queue(self):
        self.batch = self.store.queue_prediction_verification(self.run, "request-1")
        _, self.owner = self.store.claim()
        return self.store.next_prediction_verifications(self.run)

    def proof(self, item, attempt, location, literal):
        house = item["houseId"]
        point = coords(location, 0)
        pano = f"pano-{attempt}"
        self.store.prepare_shot(self.run, self.owner, house, attempt, "detail", {"point": point, "pano": pano})
        raw = f"raw {attempt}".encode()
        self.store.save_photo(self.run, self.owner, house, attempt, "jpg", raw)
        result = {"attempt": attempt, "plate": literal, "surface": "gate", "reason": "confirmed",
                  "captureSource": "native", "model": "fixture", "readsAgreed": True,
                  "ownershipVerified": True, "box": [1, 2, 30, 40]}
        return {"attempt": attempt, "sourceDigest": sha256(raw).hexdigest(), "crop": f"crop {attempt}".encode(),
                "result": result, "reading": {"literal": literal, "reason": "confirmed"}}

    def legacy_mismatch(self, item, proof):
        with self.store.write() as db:
            receipt = self.store._prediction_proof(db, self.run, item["houseId"], proof)
            for key in ("verificationBasis", "ownershipVerified", "readsAgreed", "outlineVersion", "blindLiteral"):
                receipt.pop(key, None)
            db.execute("""UPDATE survey_prediction_checks SET evidence=?,observed=?,stage=?
                WHERE run=? AND batch=? AND house=?""", (encode([receipt]), receipt["literal"],
                encode({"readerVersion": 2, "batchId": self.batch}), self.run, self.batch, item["houseId"]))
        return receipt

    def test_frozen_idempotent_queue_pause_fencing_and_single_station_correction(self):
        one, two, three = self.queue()
        self.assertEqual([item["expected"] for item in (one, two, three)], ["66", "64", "62"])
        self.assertEqual(self.store.queue_prediction_verification(self.run, "request-1"), self.batch)
        with self.assertRaises(SurveyError):
            self.store.queue_prediction_verification(self.run, "request-2")
        self.store.control(self.run, "pause")
        with self.assertRaises(Interrupted):
            self.store.advance_prediction_verification(self.run, self.owner, one, {}, None, False)
        self.store.release(self.run, self.owner)
        self.store.control(self.run, "resume")
        _, self.owner = self.store.claim()
        self.store.advance_prediction_verification(self.run, self.owner, one, {}, self.proof(one, 2, 0, "70"), False)
        with self.assertRaises(Interrupted):
            self.store.advance_prediction_verification(self.run, self.owner, one, {}, None, True)
        recovered = SurveyStore(self.store.path, self.store.evidence)
        state = recovered.snapshot(self.run)
        house = state["houses"][1]
        self.assertEqual(house["effective"]["plate"], "70")
        check = house["predictionVerification"]
        self.assertEqual((check["status"], check["expected"]), ("corrected", "66"))
        self.assertEqual(check["observed"], "70")
        self.assertEqual(recovered.zoom_photo(self.run, check["evidence"][0]["filename"]), b"crop 2")
        self.assertEqual(state["houses"][0]["effective"]["plate"], "68")
        self.assertIsNone(state["houses"][0]["predictionVerification"])
        recovered.advance_prediction_verification(self.run, self.owner, two, {}, self.proof(two, 2, 7, "64"), False)
        recovered.advance_prediction_verification(self.run, self.owner, three, {"reason": "occluded", "bestAttempt": 1}, None, True)
        recovered.finish_prediction_verification(self.run, self.owner, {three["houseId"]: {"plate": "60"}})
        state = recovered.snapshot(self.run)
        self.assertEqual(state["phase"], "report")
        self.assertEqual([state["predictionVerification"][k] for k in ("total", "done", "matched", "corrected", "unverified", "conflict")],
                         [3, 3, 1, 1, 1, 0])
        checked = state["houses"][1]
        self.assertEqual(checked["effective"]["plate"], "70")
        self.assertEqual(len(checked["predictionVerification"]["evidence"]), 1)
        self.assertEqual(state["houses"][-1]["predictionVerification"]["expected"], "62")
        self.assertEqual(state["houses"][-1]["result"]["prediction"]["plate"], "60")
        for proof in checked["predictionVerification"]["evidence"]:
            self.assertIsNotNone(recovered.zoom_photo(self.run, proof["filename"]))
        recovered.release(self.run, self.owner, done=True)
        self.assertEqual(recovered.queue_prediction_verification(self.run, "request-1"), self.batch)
        self.assertEqual(recovered.snapshot(self.run)["state"], "completed")

    def test_duplicate_human_number_and_contrary_evidence_cannot_promote(self):
        one, two, three = self.queue()
        submit = self.store.advance_prediction_verification
        submit(self.run, self.owner, one, {}, self.proof(one, 2, 0, "68"), False)
        self.legacy_mismatch(two, self.proof(two, 2, 0, "71"))
        self.legacy_mismatch(three, self.proof(three, 2, 0, "72"))
        submit(self.run, self.owner, two, {}, self.proof(two, 3, 1.5, "71"), True)
        submit(self.run, self.owner, three, {}, self.proof(three, 3, 10, "73"), False)
        state = self.store.snapshot(self.run)
        self.assertEqual(state["predictionVerification"]["conflict"], 2)
        self.assertEqual([h["predictionVerification"]["reason"] for h in state["houses"][1:]],
                         ["duplicate_number", "corrected", "conflicting_reads"])
        self.assertEqual([h["effective"]["plate"] for h in state["houses"][1:]], [None, "71", None])

    def test_new_verified_read_supersedes_an_older_unreadable_review_and_preserves_history(self):
        home = self.homes[1]["id"]
        record = {"action": "unreadable", "reason": "occluded"}
        self.store.save_review(self.run, home, record, None)
        item = self.queue()[0]
        self.store.advance_prediction_verification(self.run, self.owner, item, {}, self.proof(item, 2, 0, "66"), False)
        reviewed = self.store.snapshot(self.run)["houses"][1]
        self.assertEqual(reviewed["effective"]["plate"], "66")
        self.assertEqual(reviewed["reviews"][-1]["action"], "unreadable")
        self.assertIsNone(self.store.prediction_houses(self.run)[1]["plate_review"])

    def test_pause_and_reclaimed_lease_drop_late_images_and_checkpoints(self):
        item = self.queue()[0]
        home, stale = item["houseId"], self.owner
        self.store.prepare_shot(self.run, stale, home, 2, "detail", {"point": coords(0, 0), "pano": "station"})
        self.store.control(self.run, "pause")
        with self.assertRaises(Interrupted):
            self.store.save_photo(self.run, stale, home, 2, "jpg", b"late")
        with self.assertRaises(Interrupted):
            self.store.dispatch(self.run, stale, "plate_agent")
        self.store.control(self.run, "resume")
        with self.store.write() as db:
            db.execute("UPDATE survey_runs SET lease_until=0 WHERE id=?", (self.run,))
        _, self.owner = self.store.claim()
        with self.assertRaises(Interrupted):
            self.store.advance_prediction_verification(self.run, stale, item, {}, None, True)
        with self.assertRaises(Interrupted):
            self.store.save_photo(self.run, stale, home, 2, "jpg", b"stale")
        self.store.release(self.run, stale, done=True)
        self.assertEqual(self.store.snapshot(self.run)["state"], "running")
        self.assertIsNone(self.store.recovered_photo(self.run, home, 2))
        self.store.save_photo(self.run, self.owner, home, 2, "jpg", b"current")
        self.store.advance_prediction_verification(self.run, self.owner, item, {"reason": "occluded"}, None, True)
        check = self.store.snapshot(self.run)["houses"][1]["predictionVerification"]
        self.assertEqual((check["status"], check["bestAttempt"]), ("unverified", 2))

    def test_human_correction_after_batch_replaces_effective_literal_but_retains_photo_result(self):
        first, second, third = self.queue()
        self.store.advance_prediction_verification(self.run, self.owner, first, {}, self.proof(first, 2, 0, "66"), False)
        for item in (second, third):
            self.store.advance_prediction_verification(self.run, self.owner, item, {}, None, True)
        self.store.finish_prediction_verification(self.run, self.owner, {})
        self.store.release(self.run, self.owner, done=True)
        self.store.save_review(self.run, first["houseId"], {"action": "corrected", "literal": "66A"}, None)
        house = self.store.snapshot(self.run)["houses"][1]
        self.assertEqual(house["effective"]["plate"], "66A")
        self.assertEqual(house["predictionVerification"]["observed"], "66")

    def test_reader_upgrade_reopens_only_supplied_verified_source_once_in_same_batch(self):
        one, two, three = self.queue()
        first = self.proof(one, 2, 0, "A40")
        self.proof(one, 3, 8, "A40")
        old_stage = {"visited": [2, 3], "leads": [{"attempt": i, "possiblePlaque": True} for i in (2, 3)],
                     "reason": "unreadable", "bestAttempt": 2, "batchId": self.batch}
        self.store.advance_prediction_verification(self.run, self.owner, one, old_stage, None, True)
        self.store.advance_prediction_verification(self.run, self.owner, two, {"reason": "occluded"}, None, True)
        self.store.advance_prediction_verification(self.run, self.owner, three, {}, self.proof(three, 2, 0, "62"), False)
        self.store.finish_prediction_verification(self.run, self.owner, {one["houseId"]: {"plate": "66"}})
        self.store.release(self.run, self.owner, done=True)
        def reopen(digest):
            return self.store.reopen_prediction_evidence(self.run, self.batch, {one["houseId"]: {2: digest}})
        with self.assertRaises(SurveyError):
            reopen("wrong source")
        self.assertEqual(self.store.snapshot(self.run)["state"], "completed")
        self.assertEqual(reopen(first["sourceDigest"]), [one["houseId"]])
        self.assertEqual(reopen(first["sourceDigest"]), [])
        state = self.store.snapshot(self.run)
        self.assertEqual(state["state"], "queued")
        self.assertEqual((state["predictionVerification"]["total"], state["predictionVerification"]["done"]), (3, 2))
        self.assertEqual([h["predictionVerification"]["status"] for h in state["houses"][1:]],
                         ["pending", "unverified", "matched"])
        item, = self.store.next_prediction_verifications(self.run)
        self.assertEqual(item["expected"], "66")
        self.assertEqual(item["stage"]["readerReplayAttempts"], [2])
        self.assertEqual(item["stage"]["visited"], [2, 3])
        with self.store.write() as db:
            prior = db.execute("SELECT previous FROM survey_prediction_recoveries").fetchone()[0]
        self.assertEqual(json.loads(prior)["stage"], old_stage)
        _, owner = self.store.claim()
        self.store.advance_prediction_verification(self.run, owner, item, {**item["stage"], "readerVersion": 2}, None, True)
        self.assertEqual(reopen(first["sourceDigest"]), [])

    def test_reopen_selected_angles_keeps_prior_batch_budget_and_proof(self):
        eligible, no_leads, confirmed = self.queue()
        stamp = {"reverseBatch": self.batch, "action": "move"}
        self.store.prepare_shot(self.run, self.owner, eligible["houseId"], 2, "detail",
                                {"pano": "original", "point": coords(9, 0)}, stamp)
        self.store.dispatch(self.run, self.owner, "photo")
        self.store.save_photo(self.run, self.owner, eligible["houseId"], 2, "jpg", b"original photo")
        original = {"readerVersion": 4, "adaptiveRound": True, "batchId": self.batch, "visited": [2],
                    "checkedCrops": [{"attempt": 2, "region": [10, 10, 20, 20]}],
                    "reason": "occluded", "bestAttempt": 2, "observation": "门柱被树枝挡住"}
        for item in (eligible, no_leads):
            self.store.advance_prediction_verification(self.run, self.owner, item, original, None, True)
        self.store.advance_prediction_verification(self.run, self.owner, confirmed, {}, self.proof(confirmed, 2, 0, "B62"), False)
        self.store.finish_prediction_verification(self.run, self.owner, {})
        self.store.release(self.run, self.owner, done=True)
        before = self.store.snapshot(self.run)
        ids = [i["houseId"] for i in (eligible, no_leads, confirmed)]
        candidate = {"kind": "new_station", "pano": "unvisited", "point": coords(2, 0)}
        def new_leads(store, run, home, stage):
            return [candidate] if home["id"] == eligible["houseId"] else []
        with patch("house_survey_reverse.target_angle_leads", side_effect=new_leads) as planner:
            with self.assertRaises(SurveyError):
                self.store.reopen_prediction_angles(self.run, "superseded", ids)
            with self.assertRaises(SurveyError):
                self.store.reopen_prediction_angles(self.run, self.batch, ids + ["unknown"])
            self.assertEqual(self.store.reopen_prediction_angles(self.run, self.batch, [ids[1]]), [])
            self.assertEqual(self.store.reopen_prediction_angles(self.run, self.batch, ids), ids[:1])
            self.assertEqual(self.store.reopen_prediction_angles(self.run, self.batch, ids[:1]), [])
            self.assertEqual({call.args[2]["id"] for call in planner.call_args_list}, set(ids[:2]))
            item, = self.store.next_prediction_verifications(self.run)
            self.assertEqual((item["expected"], item["batchId"]), (eligible["expected"], self.batch))
            self.assertEqual(item["stage"], {**original, "recoverTargetAngles": True, "recoveryAngleLeads": [candidate]})
            snapshot = self.store.snapshot(self.run)
            self.assertEqual((snapshot["predictionVerification"]["done"], snapshot["predictionVerification"]["total"]), (2, 3))
            for prior, now in zip(before["houses"], snapshot["houses"]):
                self.assertEqual(prior["shots"], now["shots"])
                if prior["id"] != ids[0]:
                    self.assertEqual(prior["predictionVerification"], now["predictionVerification"])
            self.assertEqual(snapshot["usage"], before["usage"])
            _, self.owner = self.store.claim()
            consumed = {**item["stage"], "recoveryAngleLeads": []}
            self.store.advance_prediction_verification(self.run, self.owner, item, consumed, None, True)
            self.store.finish_prediction_verification(self.run, self.owner, {})
            self.store.release(self.run, self.owner, done=True)
            self.assertEqual(self.store.reopen_prediction_angles(self.run, self.batch, [ids[0]]), [])
        with self.store.write() as db:
            audit, = db.execute("SELECT previous,frames FROM survey_prediction_recoveries WHERE reader=5")
            self.assertEqual(json.loads(audit["previous"])["stage"], original)
            self.assertEqual(json.loads(audit["frames"]), [candidate])
        self.assertEqual(self.store.snapshot(self.run)["state"], "completed")

    def test_final_detail_binds_existing_station_and_crop_once_within_original_allowance(self):
        selected, second, third = self.queue()
        hid = selected["houseId"]
        anchor = self.proof(selected, 2, 3, "66")
        pose = {"pano": "new-angle", "point": coords(10, 0)}
        self.store.prepare_shot(self.run, self.owner, hid, 4, "gate", pose, {"action": "move", "reverseBatch": self.batch})
        self.store.save_photo(self.run, self.owner, hid, 4, "jpg", b"wide")
        digest = sha256(b"wide").hexdigest()
        box, region = [200, 300, 255, 325], [405, 455, 420, 466]
        moves = [{"kind": "cross_view", "sourceAttempt": 2, "sourceDigest": anchor["sourceDigest"], "sourceBox": box},
                 {"kind": "new_station", **pose}]
        stage = {**selected["stage"], "reference": {"attempt": 2}, "targetAnglesInvestigated": True, "crossJobs": [],
                 "registeredMarker": {"anchorAttempt": 2, "anchorBox": box, "anchorDigest": anchor["sourceDigest"]},
                 "rejectedCandidates": [{"attempt": 4, "sourceDigest": digest, "reason": "outside_frontage",
                                         "mount": "wall", "box": region}]}
        for item in (selected, second, third):
            self.store.advance_prediction_verification(self.run, self.owner, item, stage, None, True)
        self.store.finish_prediction_verification(self.run, self.owner, {})
        self.store.release(self.run, self.owner, done=True)
        def submit():
            return self.store.reopen_prediction_detail(self.run, self.batch, hid, 2, 4)
        self.assertEqual(submit(), [])  # No provenance for this station move.
        with self.store.write() as db:
            db.execute("INSERT INTO survey_prediction_recoveries VALUES(?,?,?,?,?,?,0)",
                       (self.run, self.batch, hid, 5, "{}", encode(moves)))
        with patch("house_survey_reverse.MAX_ADAPTIVE_VIEWS", 1):
            self.assertEqual(submit(), [])
        wide = self.store.evidence / self.run / "photos" / f"{hid}-4.jpg"
        wide.write_bytes(b"changed")
        self.assertEqual(submit(), [])
        wide.write_bytes(b"wide")
        self.assertEqual(self.store.reopen_prediction_detail(self.run, self.batch, hid, 2, 3), [])
        self.assertEqual(submit(), [hid])
        item, = self.store.next_prediction_verifications(self.run)
        self.assertEqual(item["expected"], selected["expected"])
        self.assertTrue(item["stage"]["finalDetailOnly"])
        job, = item["stage"]["recoveryAngleLeads"]
        self.assertEqual(job, {"kind": "final_detail", "sourceAttempt": 2, "sourceBox": box,
                               "sourceDigest": anchor["sourceDigest"], "attempt": 4, "targetDigest": digest, "targetBox": region})
        _, self.owner = self.store.claim()
        self.store.advance_prediction_verification(self.run, self.owner, item, item["stage"], None, True)
        self.store.finish_prediction_verification(self.run, self.owner, {})
        self.store.release(self.run, self.owner, done=True)
        self.assertEqual(submit(), [])

    def test_worker_recovers_unknown_surfaces_and_missing_second_stations_by_evidence(self):
        fixed, alternate, ordinary = self.queue()
        fixed_proof = self.proof(fixed, 2, 0, "46")
        original = {"readerVersion": 2, "visited": [2], "batchId": self.batch, "rejectedCandidates": [
            {"attempt": 2, "sourceDigest": fixed_proof["sourceDigest"], "surface": "unknown",
             "literal": "46", "reason": "unreadable", "box": [221, 630, 265, 672]}]}
        self.store.advance_prediction_verification(self.run, self.owner, fixed, original, None, True)
        wrong = self.proof(alternate, 2, 3, "77")
        self.legacy_mismatch(alternate, wrong)
        self.store.advance_prediction_verification(self.run, self.owner, ordinary,
                                                   {"readerVersion": 2, "reason": "occluded"}, None, True)
        again, = self.store.next_prediction_verifications(self.run)
        self.store.advance_prediction_verification(self.run, self.owner, again, {"readerVersion": 2}, None, True)
        self.assertEqual(self.store.snapshot(self.run)["predictionVerification"]["done"], 3)
        self.assertEqual(set(self.store.recover_prediction_reader(self.run, owner=self.owner)),
                         {fixed["houseId"], alternate["houseId"]})
        self.assertEqual(self.store.recover_prediction_reader(self.run, owner=self.owner), [])
        items = {i["houseId"]: i for i in self.store.next_prediction_verifications(self.run)}
        self.assertEqual(items[fixed["houseId"]]["stage"]["readerReplayAttempts"], [2])
        self.assertEqual(items[alternate["houseId"]]["stage"]["readerReplayAttempts"], [])
        self.assertTrue(items[alternate["houseId"]]["stage"]["independentStationReplay"])
        self.assertEqual(items[alternate["houseId"]]["excludePanos"], ["pano-2"])
        self.assertEqual(self.store.snapshot(self.run)["houses"][2]["predictionVerification"]["evidence"][0]["literal"], "77")
        for item in items.values():
            self.store.advance_prediction_verification(self.run, self.owner, item, {"readerVersion": 3}, None, True)
        self.assertEqual(self.store.recover_prediction_reader(self.run, owner=self.owner), [])
        with self.store.write() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM survey_prediction_recoveries WHERE reader=3").fetchone()[0], 2)

    def test_repeat_verification_admits_legacy_proofs_only_after_file_and_outline_checks(self):
        valid, tampered, stale = self.queue()
        records = []
        for item, literal in ((valid, "B66"), (tampered, "A64"), (stale, "A62")):
            records.append(self.legacy_mismatch(item, self.proof(item, 2, 0, literal)))
            self.store.advance_prediction_verification(self.run, self.owner, item,
                {"visited": [2], "reference": {"attempt": 2, "box": [10, 10, 40, 100]},
                 "leads": [{"attempt": 2, "possiblePlaque": True}], "observation": "门柱被遮住"}, None, True)
        forecasts = {i["houseId"]: {"plate": i["expected"]} for i in (valid, tampered, stale)}
        self.store.finish_prediction_verification(self.run, self.owner, forecasts)
        self.store.release(self.run, self.owner, done=True)
        (self.store.evidence / self.run / "zoom" / records[1]["filename"]).write_bytes(b"altered")
        with self.store.write() as db:
            db.execute("UPDATE survey_shots SET outline_version=2 WHERE run=? AND house=? AND seq=2",
                       (self.run, stale["houseId"]))
        self.store.queue_prediction_verification(self.run, "follow-up")
        self.store.queue_prediction_verification(self.run, "follow-up")
        snap = self.store.snapshot(self.run)
        self.assertEqual((snap["predictionVerification"]["total"], snap["predictionVerification"]["corrected"]), (3, 1))
        house = snap["houses"][1]
        self.assertEqual(house["effective"]["plate"], "B66")
        self.assertEqual(house["result"]["sourceBatchId"], self.batch)
        self.assertEqual([check["status"] for check in house["predictionVerification"]["history"]], ["conflict"])
        self.assertEqual(house["predictionVerification"]["evidence"][0]["sourceDigest"], records[0]["sourceDigest"])
        items = self.store.next_prediction_verifications(self.run)
        self.assertEqual([item["houseId"] for item in items], [tampered["houseId"], stale["houseId"]])
        self.assertEqual(items[0]["stage"]["priorStage"]["visitedSources"]["2"], records[1]["sourceDigest"])
        self.assertEqual(items[1]["stage"]["priorStage"]["visitedSources"], {})

    def test_two_nearby_archived_claims_for_same_plate_are_both_withheld(self):
        one, two, three = self.queue()
        for item in (one, two):
            self.legacy_mismatch(item, self.proof(item, 2, 0, "A66"))
            self.store.advance_prediction_verification(self.run, self.owner, item, {}, None, True)
        self.store.advance_prediction_verification(self.run, self.owner, three, {}, None, True)
        self.store.finish_prediction_verification(self.run, self.owner,
            {i["houseId"]: {"plate": i["expected"]} for i in (one, two, three)})
        self.store.release(self.run, self.owner, done=True)
        self.store.queue_prediction_verification(self.run, "follow-up")
        self.assertEqual(self.store.snapshot(self.run)["predictionVerification"]["done"], 0)
