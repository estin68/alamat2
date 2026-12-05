import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

from shapely.geometry import box, mapping

from addresses import selection_polygon
import google_survey_jobs
from google_survey_capture import StreetClient, SurveyPause
from google_survey_report import as_result, refresh_reviewed_pins
from house_number_vision import before_model_dispatch
from investigation import investigation_request, read_survey_frame, start_job
from survey_ledger import Ledger, SurveyActive, encode


class SurveyActivityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name)
        self.store = Ledger(path / "jobs.db", path / "doors.db")
        self.enterContext(patch.object(google_survey_jobs, "ledger", return_value=self.store))
        self.worker = self.enterContext(patch.object(google_survey_jobs, "ensure_worker"))

    def activity(self, command=None, job=None):
        return investigation_request({"operation": "survey-activity", "command": command, "jobId": job}, None, None, None)

    def request(self, operation, **fields):
        return investigation_request({"operation": operation, **fields}, None, None, None)

    def test_finishing_and_reviewing_require_a_job_id(self):
        for op in ("browser-finish", "survey-review"):
            for fields in ({}, {"jobId": []}):
                with self.subTest(op=op, fields=fields), self.assertRaisesRegex(ValueError, "investigation ID"):
                    self.request(op, **fields)

    def test_opening_a_redrawn_polygon_reads_the_registry_before_scheduling_a_scan(self):
        polygon = mapping(box(0, 0, 10, 10))
        spec = {"kind": "selection", "street": "Test Road", "doorFirst": True, "polygon": polygon}
        reviewed = [{"houseNumber": "52", "frontageEstimate": {"point": {"lng": 5, "lat": 5}}}]
        evidence = {"registeredEntrances": [], "reviewedPlates": reviewed}
        with patch.object(google_survey_jobs, "ledger", return_value=self.store), \
             patch.object(google_survey_jobs, "street_registry_evidence", return_value=evidence), \
             patch.object(google_survey_jobs, "begin") as start:
            for _ in range(2):
                local = google_survey_jobs.open_selection(spec)
                self.assertEqual((local["status"], local["scanned"], local["reviewedPlates"]), ("stored_selection", 0, reviewed))
            start.assert_not_called()
            google_survey_jobs.open_selection(spec, continue_saved=True)
            start.assert_called_once_with(spec, retry_from=None)
            start.reset_mock()
            evidence["reviewedPlates"] = []
            google_survey_jobs.open_selection(spec)
            start.assert_called_once_with(spec)

    def test_retry_from_a_completed_drawn_area_creates_one_new_job_after_release(self):
        street = "Jalan Desa Temiang 3"
        polygon = mapping(box(101.93524, 2.76051, 101.93605, 2.76063).normalize())
        spec = {"kind": "selection", "street": street, "doorFirst": True, "doorRevision": 11, "polygon": polygon}
        original = self.store.submit(spec)
        other = self.store.submit({"kind": "street", "street": "Jalan Desa Temiang 2"})
        self.store.control(other)
        saved = {"status": "needs_evidence", "sourceEngine": "google_survey", "scanned": 39, "entrances": []}
        with self.store.write() as db:
            db.execute("UPDATE jobs SET state='complete',result=? WHERE id=?", (encode(saved), original))
            self.store.charge(db, original, "vision")
        payload = {"operation": "area", "street": street, "selection": {"type": "Feature", "geometry": polygon}}

        def load(**fields):
            return investigation_request({**payload, **fields}, selection_polygon, None, None)

        self.activity("pause-all")
        with patch("investigation.frontage_review_rows", return_value=[]):
            self.assertEqual((load()["jobId"], load()["result"]["scanned"]), (original, 39))
            self.assertEqual(load(retryFrom=original)["jobId"], original)
            self.assertIsNone(self.store.claim())
            self.activity("release")
            self.assertEqual(load()["jobId"], original)
            with ThreadPoolExecutor(2) as pool:
                retried = list(pool.map(lambda _: load(retryFrom=original), range(2)))
            new = retried[0]["jobId"]
            self.assertNotEqual(new, original)
            self.assertEqual([(result["jobId"], result["status"]) for result in retried], [(new, "running")] * 2)
            self.assertEqual(load()["jobId"], new)
            self.assertEqual(load(retryFrom=original)["jobId"], new)
            _, owner, planned = self.store.claim()
            self.assertEqual(planned["polygon"], json.loads(encode(polygon)))
            self.assertEqual(planned["retryFrom"], original)
            self.store.transition(new, owner, "paused", reason="user_paused")
            self.assertEqual(load()["status"], "paused")
            self.assertEqual(load(retryFrom=new)["jobId"], new)
            self.assertEqual(self.store.claim()[0], new)

        self.assertEqual(self.store.get(other)["state"], "paused")
        self.assertEqual(json.loads(self.store.get(original)["result"]), saved)
        self.assertEqual(self.store.stats(original)[0], {"vision": 1})
        self.assertEqual(self.store.stats(new)[0], {})

    def test_redraw_reuses_a_household_even_without_a_registered_entrance(self):
        old = {"kind": "selection", "street": "Jalan Desa Temiang 3", "doorFirst": True,
               "doorRevision": 17, "polygon": mapping(box(0, 0, 10, 10))}
        job = self.store.submit(old)
        with self.store.write() as db:
            db.execute("INSERT INTO segments(job,seq,span,work) VALUES(?,0,'{}','{}')", (job,))
        spec = {**old, "polygon": mapping(box(3, 1, 9, 8))}
        report = {"households": [{"status": "verified", "number": "62"}, {"status": "inferred", "number": "64"}],
                  "counts": {"verified": 1, "inferred": 1}, "revision": 5}
        with (patch("google_survey_jobs.street_registry_evidence", return_value={"registeredEntrances": [], "reviewedPlates": []}),
              patch("google_survey_jobs.road_for", return_value=old["street"]),
              patch("survey_households.household_report", return_value=report) as inventory,
              patch("google_survey_jobs.begin") as begin):
            for query in (spec, {**spec, "number": "64"}):
                local = google_survey_jobs.open_selection(query)
                self.assertEqual((local["status"], local["householdCounts"], local["scanned"], local["entrances"]),
                                 ("stored_selection", report["counts"], 0, []))
                self.assertTrue(inventory.call_args.args[2].equals(box(3, 1, 9, 8)))
            begin.assert_not_called()
            google_survey_jobs.open_selection({**spec, "number": "24"})
            google_survey_jobs.open_selection(spec, continue_saved=True)
            self.assertEqual(begin.call_count, 2)

    def test_redrawn_area_with_only_negative_evidence_never_schedules_new_imagery(self):
        old = {"kind": "selection", "street": "Jalan Desa Temiang 4", "doorFirst": True,
               "doorRevision": 17, "polygon": mapping(box(0, 0, 10, 10))}
        job = self.store.submit(old)
        with self.store.write() as db:
            db.execute("INSERT INTO segments(job,seq,span,work) VALUES(?,0,'{}','{}')", (job,))
        spec = {**old, "polygon": mapping(box(1, 1, 8, 8))}
        slot = {"branch": 0, "side": 1, "rowId": "r", "section": 0, "station": 4, "candidateId": "roof",
                "countBasis": "visible_walls", "visibility": "no_coverage", "status": "pending", "attempts": []}
        report = {"households": [slot], "counts": {"counted": 1, "pending": 1}, "revision": 1}
        with (patch.object(google_survey_jobs, "ledger", return_value=self.store),
              patch.object(google_survey_jobs, "street_registry_evidence", return_value={"registeredEntrances": [], "reviewedPlates": []}),
              patch.object(google_survey_jobs, "begin") as begin,
              patch("survey_households.household_report", return_value=report),
              patch.object(google_survey_jobs, "mapped_selection_aims", return_value={})):
            for fields in ({}, {"number": "28"}):
                cached = google_survey_jobs.open_selection({**spec, **fields})
                self.assertEqual((cached["status"], cached["scanned"]), ("stored_selection", 0))
            route = google_survey_jobs.road_for(spec["street"])
            self.assertEqual(google_survey_jobs.plan_segments(route, spec, None, self.store), [])
            begin.assert_not_called()

    def test_cold_polygon_does_not_load_or_reaudit_answers_from_other_surveys(self):
        spec = {"kind": "selection", "street": "Jalan Desa Temiang 3", "doorFirst": True,
                "cold": True, "polygon": mapping(box(0, 0, 10, 10))}
        with (patch("google_survey_jobs.street_registry_evidence") as registry,
              patch("google_survey_jobs.begin") as begin):
            google_survey_jobs.open_selection(spec)
            begin.assert_called_once_with(spec)
            registry.assert_not_called()
        job = self.store.submit(spec)
        with patch("survey_plate_context.audit_pairs") as audit:
            self.assertEqual(google_survey_jobs.audit_photo_batch({"jobId": job})["reason"], "cold_survey")
            audit.assert_not_called()
        with (patch("survey_households.household_report", side_effect=AssertionError("consulted other household answers")),
              patch("map_range.satellite_range", return_value={}) as layout,
              patch("survey_households.street_layout", return_value=([], {}, None, [], 1))):
            cold = google_survey_jobs.survey_households({"jobId": job}, selection_polygon)
            self.assertEqual((cold["scopeStatus"], cold["registeredEntrances"], cold["blindCheck"]), ("cold_survey", [], []))
            layout.assert_called_once_with({"kind": "street"}, spec["street"], include_vision=False)

    def test_review_links_follow_exact_polygon_across_reader_and_street_label_upgrades(self):
        polygon = mapping(box(1, 1, 8, 8))
        first_spec = {"kind": "selection", "street": "Jalan Desa Temiang 11", "doorFirst": True,
                      "polygon": polygon, "doorRevision": 15}
        first, _ = google_survey_jobs.selection_job(self.store, first_spec, None)
        self.store.control(first)
        prior_key = json.loads(self.store.get(first)["spec"])["selectionKey"]
        self.store.submit({**first_spec, "polygon": mapping(box(9, 1, 10, 7))})
        current = {**first_spec, "doorRevision": 17, "streetLabel": "Jalan Desa Temiang 6"}
        retry, _ = google_survey_jobs.selection_job(self.store, current, first)
        self.assertNotEqual(retry, first)
        self.assertEqual(json.loads(self.store.get(retry)["spec"])["selectionKey"], prior_key)
        self.store.submit({**current, "number": "64"})
        self.store.submit({**current, "retryFrom": retry})
        with patch("google_survey_jobs.review_batch_links", side_effect=lambda path, jobs: jobs):
            self.assertEqual(google_survey_jobs.selection_photo_reviews(self.store, retry, current), [retry, first])
            self.assertEqual(google_survey_jobs.selection_photo_reviews(self.store, first, first_spec), [first])

    def test_reopening_an_archive_withdraws_the_pin_and_preserves_independent_optical_reads(self):
        spec = {"kind": "address", "street": "Jalan Desa Temiang 3", "number": "68"}
        job = self.store.submit(spec)
        pin = {"number": "68", "literal": "68", "status": "reused", "addressId": "registered",
               "point": {"lng": 1, "lat": 2}, "surveyProof": {"method": "operator_photo_feedback", "jobId": job}}
        other = {**pin, "number": "62", "literal": "62", "addressId": "other"}
        inferred = {"number": "66", "status": "inferred", "neighbors": ["68", "62"]}
        report = {"street": spec["street"], "cold": False, "jobId": job, "completedFrames": 1, "usage": {},
                  "budget": {}, "counts": {"reused": 2, "pending": 0, "inferred": 1},
                  "doors": [{**pin, "observedLiteral": "68", "reading": {"pose": {"pano": "original"}}}, other, inferred]}
        result = as_result(spec, report)
        with self.store.write() as db:
            db.execute("UPDATE jobs SET state='complete',result=? WHERE id=?", (encode(result), job))
        with patch("google_survey_jobs.records_for", return_value=[other]):
            restored = google_survey_jobs.current_result(self.store, self.store.get(job))
        self.assertNotIn("entrance", restored)
        self.assertEqual([e["number"] for e in restored["entrances"]], ["62"])
        self.assertEqual(restored["status"], "read")
        self.assertEqual(restored["observed"]["viewpoint"], {"pano": "original"})
        self.assertEqual(restored["report"]["counts"], {"reused": 1, "pending": 1, "inferred": 0})
        self.assertEqual(json.loads(self.store.get(job)["result"]), result)
        self.assertTrue(refresh_reviewed_pins(report, [{**other, "point": {"lng": 2, "lat": 2}}]))
        self.assertEqual(report["doors"][-1]["point"], {"lng": 2, "lat": 2})

    def test_relocated_anchor_invalidates_old_interpolation_but_replacing_proof_alone_keeps_it(self):
        point = {"lng": 1.5, "lat": 1.5}
        pin = {"number": "68", "literal": "68", "status": "reused", "addressId": "home", "point": point,
               "surveyProof": {"method": "operator_photo_feedback", "jobId": "before"}}
        new = {**pin, "surveyProof": {"method": "operator_photo_feedback", "jobId": "after", "evidence": ["new-photo"]}}
        inferred = {"status": "inferred", "number": "66", "neighbors": ["62", "68"]}
        report = {"doors": [{**pin, "evidence": ["old-photo"], "readingGate": "old-gate", "candidateId": "old-house"}, inferred],
                  "counts": {"reused": 1, "inferred": 1}}
        self.assertTrue(refresh_reviewed_pins(report, [new]))
        self.assertEqual(report["doors"], [new, inferred])
        moved = {**new, "point": {"lng": 1.6, "lat": 1.5}}
        self.assertTrue(refresh_reviewed_pins(report, [moved]))
        self.assertEqual((report["doors"], report["counts"]["inferred"]), ([moved], 0))

    def test_withdrawn_paired_pin_keeps_only_an_independently_accepted_photo_reading(self):
        captures = [{"digest": value, "pose": {"pano": value}} for value in ("first", "second")]
        door = {"status": "verified", "addressId": "home", "number": "14", "literal": "14", "reading": captures[0],
                "evidence": [{"plate": cap, "literal": "14"} for cap in captures]}
        for accepted in ("second", None):
            with self.subTest(accepted=accepted):
                report = {"doors": [door], "counts": {"newVerified": 1, "pending": 0}}
                refresh_reviewed_pins(report, [], lambda f: f["digest"] == accepted)
                self.assertEqual(report["counts"]["newVerified"], 0)
                if accepted:
                    self.assertEqual(report["doors"][0]["reading"], captures[1])
                    self.assertNotIn("point", report["doors"][0])
                else:
                    self.assertEqual(report["doors"], [])

    def test_rejecting_duplicate_wide_photo_blocks_paired_entrance_until_review_is_withdrawn(self):
        from address_resolver import entrance_location_current
        street = "Example road"
        origin = self.store.submit({"kind": "street", "street": street})
        area = {"kind": "selection", "street": street}
        normal, cold = (self.store.submit({**area, "cold": flag}) for flag in (False, True))
        corner = self.store.submit({**area, "street": "Intersecting road"})
        pose = {"pano": "first", "heading": 30, "pitch": -5, "fov": 60, "point": {"lng": 1, "lat": 2}}
        wide = {"pose": pose, "digest": "wide"}
        plate = {"pose": {**pose, "fov": 16}, "digest": "detail"}
        shots = {"original": {"pose": pose, "read": {"digest": "wide"}},
                 "other": {"pose": {**pose, "pano": "elsewhere"}, "read": {"digest": "wide"}}}
        with self.store.write() as db:
            for job in (normal, cold, corner):
                db.execute("INSERT INTO segments(job,seq,span,work) VALUES(?,0,'{}',?)", (job, encode({"shots": shots})))
        proof = {"method": "google_independent_views", "jobId": origin, "evidence": [
            {"plate": plate, "innerDoor": wide}, {"plate": {"pose": {**pose, "pano": "second"}, "digest": "second"}}]}
        def revise(job, key, action, revision=None):
            photo = google_survey_jobs.captured_photo_id(job, key, "wide")
            return self.store.save_photo_feedback(job, photo, revision, action, None, "")["revision"]
        def current():
            return entrance_location_current(self.store.namespace, {"surveyProof": proof}, "68")
        with patch("google_survey_jobs.ledger_path", return_value=self.store.path):
            revise(cold, "original", "unreadable")
            revise(corner, "original", "streetview_missing")
            revise(normal, "other", "streetview_missing")
            self.assertTrue(current())
            rev = revise(normal, "original", "unreadable")
            self.assertFalse(current())
            revise(normal, "original", "pending", rev)
            self.assertTrue(current())

    def test_removed_street_catalogue_keeps_saved_polygon_photos_and_current_registry_proof(self):
        from google_survey_capture import SurveyRoad
        street = "Removed catalogue road"
        spec = {"kind": "selection", "street": street, "doorFirst": True, "polygon": mapping(box(1, 1, 2, 2))}
        job = self.store.submit(spec)
        point = {"lng": 1.5, "lat": 1.5}
        record = {"id": "home", "street": street, "houseNumber": "68", "entrance": point,
                  "surveyProof": {"method": "operator_photo_feedback", "jobId": "new"}}
        pin = {**google_survey_jobs.registered_row(record), "surveyProof": {**record["surveyProof"], "jobId": "old"}}
        read = {"number": "12", "literal": "12", "status": "read"}
        report = {"street": street, "cold": False, "jobId": job, "completedFrames": 1, "usage": {}, "budget": {},
                  "counts": {"reused": 1, "pending": 1}, "doors": [pin, read]}
        with self.store.write() as db:
            db.execute("UPDATE jobs SET state='complete',result=? WHERE id=?", (encode(as_result(spec, report)), job))
            db.execute("INSERT INTO segments(job,seq,span,work) VALUES(?,0,'{}','{}')", (job,))
        with self.assertRaises(KeyError):
            SurveyRoad(street)
        records = {"records": [record]}
        with patch("google_survey_jobs.list_map_addresses", return_value=records):
            scoped = google_survey_jobs.survey_households({"jobId": job}, selection_polygon)
            self.assertEqual(scoped["scopeStatus"], "road_unavailable")
            self.assertEqual(scoped["geometry"], json.loads(encode(spec["polygon"])))
            restored = google_survey_jobs.snapshot(self.store, job)["result"]
            self.assertEqual(restored["entrances"][0]["surveyJob"], "new")
            records["records"] = []
            withdrawn = google_survey_jobs.snapshot(self.store, job)["result"]
            self.assertEqual((withdrawn["entrances"], withdrawn["report"]["doors"]), ([], [read]))

    def test_deleting_paused_progress_keeps_usage_and_checkpoint_and_waits_for_explicit_resume(self):
        spec = {"kind": "street", "street": "Jalan Desa Temiang 2"}
        job = self.store.submit(spec)
        _, owner, _ = self.store.claim()
        self.store.reserve(job, owner, "metadata")
        self.store.reserve(job, owner, "vision")
        with self.store.write() as db:
            db.execute("INSERT INTO segments(job,seq,span) VALUES(?,?,?)", (job, 0, "{}"))
        self.store.checkpoint(job, owner, 0, {"reading": "42"}, "已读 42 号")
        self.store.transition(job, owner, "paused", reason="google_unavailable")
        before = self.activity()

        deleted = self.activity("delete", job)
        self.assertEqual(deleted["jobs"], [])
        self.assertEqual(deleted["hiddenPausedJobIds"], [job])
        self.assertGreater(deleted["version"], before["version"])
        self.assertEqual(self.activity("delete", job)["version"], deleted["version"])
        self.assertEqual(deleted["lastStop"], before["lastStop"])

        reopened = Ledger(self.store.path, self.store.namespace)
        self.assertEqual(reopened.activity()["jobs"], [])
        self.assertEqual(reopened.active(), [])
        self.assertEqual(reopened.stats(job)[0], {"metadata": 1, "vision": 1})
        self.assertEqual(reopened.stats(job)[1]["google"], 1)
        self.assertEqual(reopened.tasks(job)[0]["work"], encode({"reading": "42"}))
        self.assertEqual(reopened.submit(spec), job)
        reopened.control(job, resume=True, automatic=True)
        self.assertIsNone(reopened.claim())

        resumed = self.activity("resume", job)
        self.assertEqual(resumed["hiddenPausedJobIds"], [])
        self.assertEqual([(row["jobId"], row["state"]) for row in resumed["jobs"]], [(job, "queued")])
        self.assertEqual(reopened.claim()[0], job)

    def test_deleting_completed_progress_reveals_older_history_and_keeps_the_result(self):
        jobs = [self.store.submit({"kind": "address", "number": str(number)}) for number in range(8)]
        result = {"report": {"doors": [{"number": "7", "status": "verified", "evidence": [{"digest": "fixture"}]}]}}
        with self.store.write() as db:
            db.executemany("UPDATE jobs SET state='complete',result=?,updated=? WHERE id=?",
                           [(encode(result), i, job) for i, job in enumerate(jobs)])
            self.store.charge(db, jobs[-1], "static")
        self.assertEqual([row["jobId"] for row in self.activity()["jobs"]], jobs[-6:][::-1])
        self.assertEqual([row["jobId"] for row in self.activity("delete", jobs[-1])["jobs"]], jobs[1:-1][::-1])
        self.assertEqual(self.request("poll", jobId=jobs[-1])["result"]["report"]["doors"], result["report"]["doors"])
        self.assertEqual(self.store.stats(jobs[-1])[0], {"static": 1})
        self.worker.assert_not_called()

    def test_delete_cannot_hide_active_jobs_or_change_another_registry(self):
        job = self.store.submit({"kind": "street", "street": "Jalan Test"})
        other = Ledger(self.store.path, self.store.path.parent / "another.db")
        foreign_job = other.submit({"kind": "street", "street": "Jalan Other"})
        other.control(foreign_job)
        with self.assertRaisesRegex(ValueError, "任务不存在"):
            self.activity("delete", foreign_job)
        with self.assertRaises(SurveyActive):
            self.activity("delete", job)
        _, owner, _ = self.store.claim()
        with self.assertRaises(SurveyActive):
            self.activity("delete", job)
        self.store.transition(job, owner, "waiting")
        with self.assertRaises(SurveyActive):
            self.activity("delete", job)
        self.assertEqual([(row["jobId"], row["state"]) for row in self.activity()["jobs"]], [(job, "waiting")])
        self.assertEqual(other.activity()["jobs"][0]["jobId"], foreign_job)

    def test_delete_temporary_work_requires_stop_or_completion(self):
        stopped = self.request("browser-start", label="Stop and delete")["jobId"]
        completed = self.request("browser-start", label="Finish and delete")["jobId"]
        with self.assertRaises(SurveyActive):
            self.activity("delete", stopped)
        self.activity("stop", stopped)
        self.request("browser-finish", jobId=completed)
        listed = self.activity("delete", stopped)["jobs"]
        self.assertEqual([(row["jobId"], row["state"]) for row in listed], [(completed, "complete")])
        self.assertEqual(self.activity("delete", completed)["jobs"], [])
        self.assertEqual(self.request("browser-google", jobId=stopped)["status"], "paused")
        self.assertEqual(self.request("browser-google", jobId=completed)["status"], "paused")

    def test_individual_pause_blocks_preview_retry_and_keeps_other_preview_available(self):
        first, other = [self.store.submit({"kind": "address", "number": str(n)}) for n in (14, 16)]
        client = StreetClient(lambda kind: self.store.reserve_preview(first, kind, separate=True))
        def fail(*args, **kwargs):
            self.activity("pause", first)
            raise OSError("fixture response interrupted")
        with patch("google_survey_capture.urlopen", side_effect=fail) as transport:
            with self.assertRaisesRegex(SurveyPause, "user_paused"):
                client.request("static", {})
        transport.assert_called_once()
        self.store.reserve_preview(other, "static", separate=True)
        self.assertEqual(self.store.stats(first)[0], {"preview": 1})
        self.assertEqual(self.store.stats(other)[0], {"preview": 1})

    def test_pause_all_protects_previously_retryable_job_after_release(self):
        spec = {"kind": "street", "street": "Jalan Desa Temiang 2"}
        job = self.store.submit(spec)
        _, owner, _ = self.store.claim()
        self.store.transition(job, owner, "paused", reason="google_unavailable")
        before = self.activity()
        held = self.activity("pause-all")
        self.assertEqual(self.activity("pause-all")["version"], held["version"])
        released = self.activity("release")
        self.assertGreater(held["lastStop"], before["lastStop"])
        self.assertEqual(released["lastStop"], held["lastStop"])
        self.assertGreater(released["version"], held["version"])
        with patch.object(google_survey_jobs, "google_ready", return_value=True):
            self.assertEqual(google_survey_jobs.begin(spec)["status"], "paused")
        self.assertIsNone(self.store.claim())
        self.activity("resume", job)
        self.assertEqual(self.store.claim()[0], job)

    def test_upgrade_preserves_a_hold_from_an_older_ledger(self):
        job = self.store.submit({"kind": "street", "street": "Jalan Test"})
        with self.store.write() as db:
            db.execute("INSERT INTO survey_holds VALUES(?)", (self.store.namespace,))
            db.execute("UPDATE jobs SET state='paused',reason='google_quota' WHERE id=?", (job,))
        upgraded = Ledger(self.store.path, self.store.namespace)
        upgraded.hold(False)
        upgraded.control(job, resume=True, automatic=True)
        self.assertIsNone(upgraded.claim())
        self.assertGreater(upgraded.activity()["lastStop"], 0)

    def test_a_stale_evidence_request_cannot_continue_after_release_or_resume(self):
        job = self.store.submit({"kind": "street", "street": "Jalan Test"})
        before = self.store.preview_version(job)
        self.activity("pause", job)
        self.activity("resume", job)
        with self.assertRaises(SurveyPause):
            self.store.reserve_preview(job, "static", expected=before)
        _, owner, _ = self.store.claim()
        self.store.transition(job, owner, "complete", result={})
        before = self.store.preview_version(job)
        self.activity("pause-all")
        requested_while_held = self.store.preview_version(job)
        self.activity("release")
        with self.assertRaises(SurveyPause):
            self.store.reserve_preview(job, "static", expected=before)
        with self.assertRaises(SurveyPause):
            self.store.reserve_preview(job, "static", expected=requested_while_held)
        self.store.reserve_preview(job, "static", separate=True, expected=self.store.preview_version(job))
        self.assertEqual(self.store.stats(job)[0], {"preview": 1})

    def test_paused_selection_poll_reads_latest_segment_not_previous_report(self):
        spec = {"kind": "selection", "street": "Jalan Desa Temiang 2", "doorFirst": True, "cold": True}
        job = self.store.submit(spec)
        _, owner, _ = self.store.claim()
        with self.store.write() as db:
            db.execute("INSERT INTO segments(job,seq,span) VALUES(?,?,?)", (job, 0, encode({"span": [0, 0, 25]})))
            db.execute("UPDATE jobs SET result=? WHERE id=?", (encode({"status":"survey", "report":{"doors":[]}}), job))
        reading = {"number": "42", "literal": "42/J2", "status": "read",
                   "reading": {"digest": "fixture", "pose": {"pano": "p42"}, "bounds": [30, 20, 65, 45]}}
        self.store.checkpoint(job, owner, 0, {"completedDoors": [reading]}, "完成第一张照片")
        self.assertEqual(self.request("poll", jobId=job)["surveyReport"]["doors"], [reading])
        with (patch.object(google_survey_jobs, "google_ready", return_value=True),
              patch.object(google_survey_jobs, "evidence_preview", return_value={"image": "synthetic"}) as preview):
            self.assertEqual(self.request("survey-evidence", jobId=job, number="42")["status"], "available")
            self.assertEqual(preview.call_args.args[1], reading["reading"])
        self.activity("pause", job)
        self.assertEqual(self.request("poll", jobId=job)["result"]["report"]["doors"], [reading])
        reopened = Ledger(self.store.path, self.store.namespace)
        result = google_survey_jobs.snapshot(reopened, job)
        self.assertEqual((result["status"], result["result"]["report"]["doors"]), ("paused", [reading]))
        self.assertEqual(reopened.stats(job)[0], {})
        self.worker.assert_not_called()

    def test_area_resume_only_unblocks_children_held_by_the_area(self):
        area = self.store.submit({"kind": "area"})
        children = [self.store.submit({"kind": "street", "street": str(i)}) for i in range(2)]
        with self.store.write() as db:
            for i, child in enumerate(children):
                db.execute("INSERT INTO segments(job,seq,span) VALUES(?,?,?)", (area, i, encode({"child": child})))
        self.activity("pause", children[0])
        self.activity("pause", area)
        self.activity("pause-all")
        self.activity("release")
        self.activity("resume", area)
        self.assertEqual(self.store.get(children[0])["reason"], "user_paused")
        self.assertEqual(self.store.get(children[1])["state"], "queued")
        with self.store.write() as db:
            db.execute("UPDATE jobs SET state='paused',reason='google_unavailable' WHERE id IN (?,?)", (area, children[1]))
        self.store.control(area, resume=True, automatic=True)
        self.assertEqual(self.store.get(children[0])["state"], "paused")
        self.assertEqual(self.store.get(children[1])["state"], "queued")

    def test_late_worker_result_cannot_restart_a_stopped_browser_followup(self):
        first, release = Event(), Event()
        def work(_):
            first.set()
            release.wait(5)
            return {"status": "needs_evidence", "streetWalk": {"stopReason": "cancelled"}}
        job = start_job(work, browser_street=True, browser_followup=True)["jobId"]
        try:
            self.assertTrue(first.wait(3))
            self.activity("stop", job)
            self.assertEqual(self.request("poll", jobId=job)["result"]["status"], "cancelled")
        finally:
            release.set()
        import investigation
        with investigation.LOCK:
            entry = investigation.JOBS[job]
        deadline = monotonic() + 3
        while monotonic() < deadline and "result" not in entry:
            sleep(.005)
        self.assertEqual(entry["result"]["status"], "cancelled")
        self.assertEqual(self.request("poll", jobId=job)["result"], {"status": "cancelled"})
        self.assertEqual(self.request("browser-google", jobId=job)["status"], "paused")

    def test_browser_followup_uses_its_original_job_id_until_finished_or_stopped(self):
        job = start_job(lambda _: {"status": "needs_evidence"}, browser_followup=True, browser_street=True)["jobId"]
        deadline = monotonic() + 3
        while monotonic() < deadline:
            poll = self.request("poll", jobId=job)
            if poll["status"] == "complete":
                break
            sleep(.005)
        self.assertEqual(poll["result"]["browserJobId"], job)
        self.assertEqual(self.request("browser-google", jobId=job)["status"], "reserved")
        def read(frame):
            before_model_dispatch()
            return {"status": "read"}
        with patch("investigation.read_street_frame", side_effect=read) as model:
            self.assertEqual(read_survey_frame({"jobId": job, "vision": True}), {"status": "read"})
            first = next(row for row in self.activity()["jobs"] if row["jobId"] == job)
            self.assertEqual((first["state"], first["google"], first["openai"]), ("running", 1, 1))
            self.activity("stop", job)
            self.assertEqual(self.request("browser-finish", jobId=job)["status"], "cancelled")
            self.assertEqual(read_survey_frame({"jobId": job, "vision": True})["status"], "paused")
            self.assertEqual(self.request("browser-google", jobId=job)["status"], "paused")
            model.assert_called_once()

        other = self.request("browser-start", label="Separate street")["jobId"]
        self.request("browser-finish", jobId=other)
        row = next(row for row in self.activity("stop", other)["jobs"] if row["jobId"] == other)
        self.assertEqual(row["state"], "complete")

    def test_abbreviated_scope_counts_model_and_web_and_stays_local_under_hold(self):
        fields = {"houseNumber": "14", "street": "Jalan Lama", "postcode": "70200", "locality": "Temiang",
                  "city": None, "state": None}
        def extract(*args, **kwargs):
            before_model_dispatch()
            return fields
        with patch.dict("os.environ", {"OPENAI_API_KEY": "fixture"}), \
                patch("short_address_search.ask_vision", side_effect=extract) as model, patch("openai.OpenAI") as client:
            responses = client.return_value.__enter__.return_value.responses
            responses.create.return_value.output = []
            self.request("scope", address="14 Jalan Lama Temiang 70200")
            self.assertEqual(self.activity()["jobs"][0]["openai"], 2)
            responses.create.assert_called_once()
            self.activity("pause-all")
            fallback = self.request("scope", address="14 Temiang 70200")
            self.assertEqual((fallback["status"], fallback["houseNumber"]), ("candidates", "14"))
            self.assertEqual(model.call_count, 1)
            self.assertEqual(responses.create.call_count, 1)
            self.activity("release")

            def pause_after_extraction(*args, **kwargs):
                before_model_dispatch()
                self.activity("pause-all")
                self.activity("release")
                return fields
            model.side_effect = pause_after_extraction
            self.assertEqual(self.request("scope", address="14 Jalan Lama Temiang 70200")["status"], "cancelled")
            self.assertEqual(responses.create.call_count, 1)

    def test_monitor_counts_all_entry_points_without_waking_or_fetching_evidence(self):
        def submit(kind):
            return self.store.submit({"kind": kind, "street": "Jalan Test", "postcode": "70200", "revision": "test"})

        for kind in ("frontage", "selection", "address"):
            submit(kind)
        area, street = submit("area"), submit("street")
        other = Ledger(self.store.path, self.store.path.parent / "another.db")
        other.submit({"kind": "street", "street": "Unrelated"})
        with self.store.write() as db:
            db.execute("INSERT INTO segments(job,seq,span) VALUES(?,?,?)", (area, 0, encode({"child": street})))
            for seq in range(3):
                db.execute("INSERT INTO segments(job,seq,span,result) VALUES(?,?,?,?)",
                           (street, seq, "{}", "{}" if seq < 2 else None))
            for kind in ("metadata", "static", "preview", "agent", "vision"):
                self.store.charge(db, street, kind)
            db.execute("UPDATE jobs SET state='complete' WHERE id=?", (street,))
            db.execute("UPDATE jobs SET state='waiting' WHERE id=?", (area,))
        for _ in range(2):
            data = self.activity()
            self.assertFalse(data["held"])
            jobs = {row["kind"]: row for row in data["jobs"]}
            self.assertEqual(len(data["jobs"]), 5)
            self.assertEqual(set(jobs), {"frontage", "selection", "address", "area", "street"})
            for kind, progress in (("street", (2, 3)), ("area", (1, 1))):
                row = jobs[kind]
                self.assertEqual((row["done"], row["total"]), progress)
                self.assertEqual((row["google"], row["openai"]), (3, 2))
        self.worker.assert_not_called()

    def test_stop_survives_reload_retries_and_new_submissions_and_preserves_checkpoint(self):
        job = self.store.submit({"kind": "frontage", "street": "Jalan Test", "postcode": "70200", "revision": "test"})
        _, owner, _ = self.store.claim()
        with self.store.write() as db:
            db.execute("INSERT INTO segments(job,seq,span) VALUES(?,?,?)", (job, 0, "{}"))
        self.store.checkpoint(job, owner, 0, {"read": "14"}, "第一机位已读到门牌")
        dispatched, finish = Event(), Event()
        def response(*_args, **_kwargs):
            dispatched.set()
            finish.wait(5)
            raise OSError("fixture transport")
        with patch("google_survey_capture.urlopen", side_effect=response) as transport, ThreadPoolExecutor(1) as pool:
            client = StreetClient(lambda kind: self.store.reserve(job, owner, kind))
            call = pool.submit(client.request, "metadata", {})
            try:
                self.assertTrue(dispatched.wait(3))
                self.assertTrue(self.activity("pause-all")["held"])
            finally:
                finish.set()
            with self.assertRaisesRegex(SurveyPause, "detached"):
                call.result(5)
            self.assertEqual(transport.call_count, 1)
        with self.assertRaisesRegex(SurveyPause, "detached"):
            self.store.reserve(job, owner, "vision")
        with self.assertRaisesRegex(SurveyPause, "global_hold"):
            self.store.reserve_preview(job, "static", separate=True)
        restarted = Ledger(self.store.path, self.store.namespace)
        new = restarted.submit({"kind": "selection", "street": "Jalan Other"})
        self.assertIsNone(restarted.claim())
        self.assertTrue(restarted.activity()["held"])
        with self.assertRaisesRegex(ValueError, "开启自动找门牌"):
            self.activity("resume", job)
        self.assertFalse(self.activity("release")["held"])
        self.assertIsNone(restarted.claim())
        self.activity("resume", job)
        self.assertEqual(restarted.get(new)["state"], "paused")
        self.assertEqual(restarted.claim()[0], job)
        self.assertEqual(restarted.tasks(job)[0]["work"], '{"read":"14"}')
        self.assertEqual(restarted.stats(job)[0], {"metadata": 1})
        self.worker.assert_called_once()

    def test_single_pause_does_not_affect_other_jobs_or_resume_on_search(self):
        spec = {"kind": "address", "street": "Jalan Test", "number": "14"}
        job = self.store.submit(spec)
        new = self.store.submit({**spec, "number": "16"})
        self.activity("pause", job)
        self.store.control(job, resume=True, automatic=True)
        self.assertEqual(self.store.submit(spec), job)
        self.assertEqual(self.store.get(job)["state"], "paused")
        self.assertEqual(self.store.claim()[0], new)
        foreign = Ledger(self.store.path, self.store.path.parent / "foreign.db")
        other = foreign.submit(spec)
        self.activity("pause-all")
        self.assertEqual(foreign.get(other)["state"], "queued")
        with self.assertRaises(ValueError):
            self.activity("pause", other)

    def test_temporary_job_stops_before_the_next_model_dispatch(self):
        first, advance, ended = Event(), Event(), Event()
        def work(job):
            before_model_dispatch()
            first.set()
            advance.wait(5)
            try:
                before_model_dispatch()
                self.fail("A stopped job dispatched another model request")
            finally:
                ended.set()
        started = start_job(work, label="Jalan Test")
        try:
            self.assertTrue(first.wait(3))
            row = next(row for row in self.activity()["jobs"] if row["jobId"] == started["jobId"])
            self.assertEqual((row["state"], row["openai"], row["google"]), ("running", 1, None))
            self.activity("pause-all")
            self.assertEqual(start_job(work), {"status": "paused", "reason": "global_hold"})
        finally:
            advance.set()
        self.assertTrue(ended.wait(3))
        row = next(row for row in self.activity()["jobs"] if row["jobId"] == started["jobId"])
        self.assertEqual((row["state"], row["openai"]), ("stopped", 1))

    def test_browser_frame_paid_retry_checks_global_hold(self):
        def frame(_):
            before_model_dispatch()
            self.activity("pause-all")
            before_model_dispatch()
            self.fail("A paid retry was allowed after pause-all")

        with patch("investigation.read_street_frame", side_effect=frame) as read:
            for _ in range(2):
                self.assertEqual(read_survey_frame({"vision": True}), {"status": "paused", "reason": "global_hold"})
            self.assertEqual(read.call_count, 1)

    def test_legacy_frame_stays_stopped_across_a_rapid_release(self):
        def frame(_):
            before_model_dispatch()
            self.activity("pause-all")
            self.activity("release")
            before_model_dispatch()
            self.fail("The previous frame sent a second model request after release")

        with patch("investigation.read_street_frame", side_effect=frame):
            self.assertEqual(read_survey_frame({"vision": True})["status"], "paused")
        [row] = self.activity()["jobs"]
        self.assertEqual((row["state"], row["openai"]), ("stopped", 1))
