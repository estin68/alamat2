import json
import math
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image
from shapely.geometry import MultiLineString, Point, box, mapping

from google_survey_jobs import audit_photo_batch, captured_photos
from house_number_vision import VisionError
from household_numbers import number_rows, suggest_brackets
from survey_households import anchor_targets, blind_check, household_report
from survey_ledger import Ledger
from survey_plate_context import audit_doorway_endpoints, audit_pairs, bind_current_frames, changed_rejection, check_view, frame_key
from survey_selection_map import selection_map


def homes(numbers):
    return [{"slotId": str(i), "candidateId": str(i), "rowId": "r", "branch": 0, "section": 0,
             "side": 1, "station": i*6, "countBasis": "visible_walls",
             "status": "verified" if n else "pending", "number": n, "photos": [f"photo-{i}"] if n else [],
             "visibility": "not_surveyed", "attempts": []} for i,n in enumerate(numbers)]


class NumberingTests(unittest.TestCase):
    def test_photographed_endpoint_suggests_an_interval_without_confirming_the_homes(self):
        row = homes(["68", None, None, None])
        row[0]["photos"] = [{"pano": "west", "href": "wide-west"}]
        lead = {"number": "62", "photo": {"pano": "east", "href": "wide-east"}}
        row[3]["plateLeads"] = [lead]
        suggest_brackets(number_rows(row))
        self.assertEqual([s["suggestion"]["number"] for s in row[1:3]], ["66", "64"])
        self.assertEqual([a["verified"] for a in row[1]["suggestion"]["anchors"]], [True, False])
        self.assertEqual([s["status"] for s in row], ["verified", "pending", "pending", "pending"])
        self.assertEqual([s["number"] for s in row], ["68", None, None, None])
        for change in ("same_view", "junction", "contradiction", "duplicate", "wrong_count"):
            with self.subTest(change=change):
                sample = deepcopy(row)
                for s in sample:
                    s.pop("suggestion", None)
                if change == "same_view":
                    sample[3]["plateLeads"][0]["photo"]["pano"] = "west"
                elif change == "junction":
                    sample[2]["breakBefore"] = True
                elif change == "contradiction":
                    sample[2]["plateLeads"] = [{"number": "37", "photo": {"pano": "other"}}]
                elif change == "duplicate":
                    sample.append({**homes([None])[0], "slotId": "other", "rowId": "other", "plateLeads": [lead]})
                else:
                    sample[3]["plateLeads"][0]["number"] = "60"
                suggest_brackets(sample)
                self.assertFalse(any(s.get("suggestion") for s in sample))

    def test_brackets_ordered_slots_in_both_directions_without_extrapolating(self):
        for a,b,m,n in (("14","20","16","18"),("20","14","18","16"),("15","21","17","19")):
            row = homes([None,a,None,None,b,None])
            number_rows(list(reversed(row)))
            self.assertEqual([s["number"] for s in row], [None,a,m,n,b,None])
            for s in row[2:4]:
                self.assertEqual((s["status"],s["between"]), ("inferred",2))
                self.assertEqual([(p["slotId"],p["photos"]) for p in s["anchors"]], [("1",["photo-1"]),("4",["photo-4"])])

    def test_ineligible_intervals_abstain(self):
        for numbers in (["14",None,"20"], ["14",None,None,None,"20"], ["14A",None,None,"20"], ["14",None,None], ["14",None,"19"]):
            self.assertFalse(any(s["status"]=="inferred" for s in number_rows(homes(numbers))))
        for mutation in ({"side":-1}, {"branch":1}, {"rowId":"other"}, {"section":1},
                         {"breakBefore":True}, {"status":"gap","countBasis":None}, {"status":"conflict"}):
            row = homes(["14",None,None,"20"])
            row[2].update(mutation)
            self.assertFalse(any(s["status"]=="inferred" for s in number_rows(row)))

    def test_only_affected_intervals_are_blocked_and_numbers_are_unique(self):
        row = homes(["14",None,"18",None,"25",None,"29"])
        number_rows(row)
        self.assertEqual([s["number"] for s in row], ["14","16","18",None,"25","27","29"])
        self.assertEqual(row[3]["reason"],"sequence_mismatch")
        row = homes(["14",None,"18","16"])
        number_rows(row)
        self.assertEqual(row[1]["status"],"conflict")
        row = homes(["14",None,"18",None,"14"])
        number_rows(row)
        self.assertEqual([row[i]["status"] for i in (0,4)], ["conflict","conflict"])
        self.assertFalse(any(s["status"]=="inferred" for s in row))

    def test_competing_photographed_numbers_hold_only_the_affected_interval(self):
        for clue in ({"plateLeads": [{"number": "37"}]}, {"reviewedNumbers": ["37"]}):
            row = homes(["14", None, None, "20", None, "24"])
            row[1].update(clue)
            number_rows(row)
            self.assertEqual([s["status"] for s in row], ["verified", "conflict", "pending", "verified", "inferred", "verified"])
            self.assertIsNone(row[2]["number"])
        row = homes(["14", None, None, "20"])
        row[1]["plateLeads"] = [{"number": "16"}]
        self.assertEqual([s["number"] for s in number_rows(row)], ["14", "16", "18", "20"])

    def test_blind_evaluation_counts_wrong_houses_and_uses_no_hidden_readings(self):
        row = homes(["14","16","18","20"])
        self.assertEqual(blind_check(row)[1],{"hidden":2,"eligible":2,"predicted":2,"correct":2,"errors":[]})
        row[1]["number"],row[2]["number"] = row[2]["number"],row[1]["number"]
        result = blind_check(row)[1]
        self.assertEqual((result["predicted"],result["correct"]), (2,0))
        self.assertEqual({e["slotId"] for e in result["errors"]},{"1","2"})
        self.assertEqual(blind_check(homes(["14",None,None,"20"]))[1]["eligible"],0)

    def test_planning_spends_only_on_uninvestigated_homes(self):
        row = homes([None]*9)
        for i,n in ((2,"42"),(3,"42"),(5,"52")):
            row[i]["attempts"] = [{"readings":[n],"pano":str(j)} for j in range(2)]
        selected = anchor_targets(row)
        self.assertEqual(selected, {"0", "4", "8"})
        for slot in row:
            slot["visibility"] = "no_coverage"
        self.assertEqual(anchor_targets(row), set())
        row[4].update(visibility="not_surveyed", captureNotes=[{"text": "屋门被遮挡"}])
        self.assertEqual(anchor_targets(row), set())
        self.assertEqual(anchor_targets(number_rows(homes(["14",None,None,"20"]))),set())


class StoredHouseholdTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)
        self.store = Ledger(path/"survey.sqlite3",path/"addresses.sqlite3")
        self.street = "Example Road"
        self.route = SimpleNamespace(street=self.street, road=MultiLineString([[(0,0),(36,0)]]),
            junctions=[], roofs=[], project=lambda x,y:(x,y), coordinate=lambda p:{"lng":p.x,"lat":p.y},
            point=lambda record:Point(record["point"]["lng"],record["point"]["lat"]))
        self.cells = [mapping(box(i*6+2,5,i*6+8,13)) for i in range(4)]
        self.features = [{"geometry":g,"properties":{"kind":"house","id":f"roof-{i}","street":self.street,
                          "rowId":"r","countBasis":"visible_walls"}} for i,g in enumerate(self.cells)]
        self.other_features = []
        def geometry(result, street):
            features = self.features if street is not None else self.features + self.other_features
            return {**result,"geometry":{"features":deepcopy(features)},"satelliteScan":{"coverage":1.0}}
        self.enterContext(patch("survey_households.satellite_range",side_effect=geometry))
        self.records = []
        self.reviewed = []
        self.enterContext(patch("map_address_registry.list_map_addresses",
            side_effect=lambda *_: {"records": self.records, "reviewedPlates": self.reviewed}))
        self.job = self.store.submit({"kind":"selection","street":self.street,"polygon":mapping(box(1,4,27,14)),
                                     "doorFirst":True,"doorRevision":15})
        self.links = []
        shots = {}
        for i,n in enumerate(("14","16","18","20")):
            pose = {"pano":f"pano-{i}","point":{"lng":i*6+5,"lat":0},"fov":48,"heading":0,"pitch":0}
            shots[n] = {"pose":pose,"mode":"first","aim":{"lng":i*6+5,"lat":5},"candidateId":f"roof-{i}",
                        "viewRole":"wide","doorVisible":True, "read":{"digest":f"d-{i}","reader":"ocr","marks":[{"literal":n}]}}
        with self.store.write() as db:
            db.execute("INSERT INTO segments(job,seq,span,work) VALUES(?,0,'{}',?)",(self.job,json.dumps({"shots":shots})))
        self.photos = captured_photos(self.store,self.job,records=[])[0]

    def confirm(self, index):
        p = self.photos[index]
        self.store.save_photo_feedback(self.job,p["id"],None,"correct",p["readings"][0],"")
        self.records.append({"id":str(index),"street":self.street,"houseNumber":p["readings"][0],
            "entrance":{"lng":index*6+5,"lat":5},"surveyProof":{"method":"operator_photo_feedback","jobId":self.job,"photoId":p["id"]}})

    def test_dated_observation_survives_reopen_and_is_never_a_numbering_anchor(self):
        from household_observations import import_observations, saved_household_record

        home = household_report(self.store, self.route)["households"][1]
        photo = self.photos[1]
        note = {"slotId": home["slotId"], "jobId": self.job, "anchor": "house-2", "label": "放大未读号",
                "text": "门楣的字形模糊。", "photos": [{"id": photo["id"], "label": "屋门特写"}]}
        study = {"report": "/areas/field-study.html", "observedOn": "2026-12-02", "observations": [note]}
        with patch("google_survey_jobs.road_for", return_value=self.route):
            self.assertEqual(import_observations(self.store, study), 1)
            self.assertEqual(import_observations(self.store, study), 0)
            with self.assertRaises(ValueError):
                import_observations(self.store, {**study, "observations": [{**note, "slotId": "9"*20}]})
            with self.assertRaisesRegex(ValueError, "another household"):
                import_observations(self.store, {**study, "observations": [{**note,
                    "photos": [{"id": self.photos[2]["id"], "label": "屋门特写"}]}]})
        reopened = Ledger(self.store.path, self.store.namespace)
        homes = household_report(reopened, self.route)["households"]
        record = saved_household_record(reopened, home["slotId"])["household"]
        self.assertEqual((record["status"], record["number"], record["captureNotes"][0]["text"]), ("pending", None, note["text"]))
        self.assertEqual(record["captureNotes"][0]["photos"][0]["href"], photo["href"])
        self.assertFalse(any("captureNotes" in s for s in homes if s["slotId"] != home["slotId"]))
        self.confirm(0)
        self.confirm(3)
        household_report(reopened, self.route)
        inferred = saved_household_record(reopened, home["slotId"])["household"]
        self.assertEqual((inferred["status"], inferred["number"], [a["number"] for a in inferred["anchors"]]), ("inferred", "16", ["14", "20"]))
        self.assertEqual(inferred["captureNotes"], record["captureNotes"])
        self.features.pop(1)
        household_report(reopened, self.route)
        self.assertTrue(saved_household_record(reopened, home["slotId"])["archived"])

    def test_reviewed_registry_numbers_survive_reopening_and_guide_only_unverified_households(self):
        self.reviewed.extend([
            {"id": "west", "street": self.street, "houseNumber": "44", "plateText": "44",
             "frontageEstimate": {"point": {"lng": 15, "lat": 5}}, "reviewHref": "http://example.test/review#frame-1"},
            {"id": "east", "street": self.street, "houseNumber": "52",
             "frontageEstimate": {"point": {"lng": 23, "lat": 5}}},
            {"id": "wrong", "street": "Other Road", "houseNumber": "44",
             "frontageEstimate": {"point": {"lng": 15, "lat": 5}}},
            {"id": "unknown", "street": self.street, "houseNumber": "13", "capturePoint": {"lng": 15, "lat": 5}},
        ])
        cut = box(10, 4, 18, 14)
        report = household_report(self.store, self.route, cut)
        self.assertEqual([p["id"] for p in report["reviewedPlates"]], ["west"])
        self.assertEqual(report["reviewedPlates"][0]["reviewHref"], self.reviewed[0]["reviewHref"])
        self.assertEqual((report["counts"]["verified"], report["counts"]["inferred"]), (0, 0))
        whole = household_report(self.store, self.route)
        self.assertEqual(set(p["id"] for p in whole["reviewedPlates"]), {"west", "east", "unknown"})
        self.assertTrue(any("44" in s.get("reviewedNumbers", []) for s in whole["households"]))
        self.reviewed.clear()
        self.assertFalse(household_report(self.store, self.route, cut)["reviewedPlates"])

    def test_unlocated_operator_literal_keeps_its_photo_without_claiming_a_house(self):
        self.confirm(0)
        self.confirm(3)
        self.records.pop(0)
        selection = box(1, 4, 27, 14)
        report = household_report(self.store, self.route, selection)
        self.assertEqual((report["counts"]["verified"], report["counts"]["inferred"]), (1, 0))
        self.assertEqual([p["houseNumber"] for p in report["registeredEntrances"]], ["20"])
        review, = report["reviewedPlates"]
        self.assertEqual((review["houseNumber"], review["reviewHref"]), ("14", self.photos[0]["href"]))
        self.assertNotIn("entrance", review)
        self.assertNotIn("frontageEstimate", review)
        self.assertEqual(household_report(self.store, self.route, box(2, 5, 8, 13))["reviewedPlates"], [])
        self.reviewed.append(dict(review))
        self.assertEqual(len(household_report(self.store, self.route)["reviewedPlates"]), 1)
        self.reviewed.clear()
        p = self.photos[0]
        revision = self.store.photo_feedback(self.job)[p["id"]]["revision"]
        self.store.save_photo_feedback(self.job, p["id"], revision, "pending", None, "")
        self.assertEqual(household_report(self.store, self.route)["reviewedPlates"], [])

    def test_feedback_revisions_scopes_and_geometry(self):
        before = household_report(self.store,self.route)
        self.assertEqual(before["counts"]["pending"],4)
        self.confirm(0)
        self.confirm(3)
        report = household_report(self.store,self.route)
        self.assertEqual(report["counts"]["inferred"],2)
        inferred = report["households"][1]
        self.assertEqual(inferred["number"],"16")
        self.assertEqual([a["photos"][0]["href"] for a in inferred["anchors"]], [self.photos[i]["href"] for i in (0,3)])
        cropped = household_report(self.store,self.route,box(9,4,19,14))
        self.assertEqual([s["slotId"] for s in cropped["households"]],[s["slotId"] for s in report["households"][1:3]])
        self.assertEqual(report["revision"],cropped["revision"])
        self.assertTrue(all(s["selectionJobs"] == [self.job] for s in cropped["households"]))
        reopened = Ledger(self.store.path,self.store.namespace)
        self.assertEqual(household_report(reopened,self.route)["revision"],report["revision"])
        p = self.photos[3]
        revision = self.store.photo_feedback(self.job)[p["id"]]["revision"]
        self.store.save_photo_feedback(self.job,p["id"],revision,"pending",None,"")
        self.records.pop()
        withdrawn = household_report(reopened,self.route)
        self.assertEqual((withdrawn["counts"]["verified"],withdrawn["counts"]["inferred"]),(1,0))
        self.assertGreater(withdrawn["revision"],report["revision"])
        self.features[1]["properties"]["kind"] = "unresolved"
        self.assertEqual(household_report(reopened,self.route)["counts"]["gap"],1)
        with reopened.write() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM survey_household_revisions").fetchone()[0],4)

    def test_delayed_revision_reads_the_latest_registry_after_acquiring_the_writer(self):
        waiting, release = threading.Event(), threading.Event()
        caller = threading.current_thread()
        writer = self.store.write

        @contextmanager
        def delayed_write():
            if threading.current_thread() is not caller:
                waiting.set()
                self.assertTrue(release.wait(5))
            with writer() as db:
                yield db

        with patch.object(self.store, "write", delayed_write), ThreadPoolExecutor(max_workers=1) as pool:
            delayed = pool.submit(household_report, self.store, self.route)
            try:
                self.assertTrue(waiting.wait(5))
                self.confirm(0)
                self.confirm(3)
                latest = household_report(self.store, self.route)
            finally:
                release.set()
            final = delayed.result(timeout=5)
        self.assertEqual((final["revision"], final["counts"]["inferred"]), (latest["revision"], 2))

    def test_junction_only_interrupts_the_houses_on_its_own_side(self):
        self.confirm(0)
        self.confirm(3)
        self.route.junctions = [Point(13, 0)]
        self.route.neighbors = MultiLineString([[(13, 0), (13, -8)]])
        self.assertEqual(household_report(self.store, self.route)["counts"]["inferred"], 2)
        self.route.neighbors = MultiLineString([[(13, 0), (13, 8)]])
        self.assertEqual(household_report(self.store, self.route)["counts"]["inferred"], 0)

    def test_two_independent_owned_views_are_required_to_locate_an_automatic_anchor(self):
        shots = {}
        for i,x in enumerate((8,14)):
            heading = math.degrees(math.atan2(11-x,6)) % 360
            pose = {"pano":f"view-{i}", "point":{"lng":x,"lat":0}, "heading":heading, "pitch":0,"fov":48}
            shots[str(i)] = {"mode":"first", "viewRole":"wide", "pose":pose,
                "read":{"reader":"vision","digest":f"img-{i}","door":[300,275,340,365],
                        "marks":[{"number":"42","literal":"42","angle":[heading,0],"box":[300,275,340,365],"gate":[190,210,440,415]}]}}
        def refresh():
            with self.store.write() as db:
                db.execute("UPDATE segments SET work=? WHERE job=?", (json.dumps({"shots":shots}), self.job))
            return household_report(self.store,self.route)["households"]
        slots = refresh()
        self.assertEqual([(s["number"],s["order"]) for s in slots if s["status"]=="verified"], [("42",2)])
        self.assertEqual(len(slots[1]["photos"]),2)
        shots["1"]["pose"]["pano"] = "view-0"
        self.assertEqual(refresh()[1]["status"],"pending")
        shots["1"]["pose"]["pano"] = "view-1"
        del shots["1"]["read"]["door"]
        self.assertEqual(refresh()[1]["status"],"pending")

    def test_satellite_map_preserves_selection_and_reuses_household_result(self):
        self.confirm(0)
        self.confirm(3)
        report = household_report(self.store, self.route)
        report["geometry"] = mapping(box(1,4,27,14))
        with patch("survey_selection_map.raster_for",return_value=None):
            with Image.open(BytesIO(selection_map(report,self.route))) as rendered:
                self.assertEqual((rendered.format,rendered.width),("PNG",1000))
                colors = {c for _,c in rendered.getcolors(rendered.width*rendered.height)}
                self.assertTrue({(116,255,181), (255,203,104), (64,199,255)} <= colors)

    def test_saved_png_remains_available_after_a_street_leaves_the_catalogue(self):
        from addresses import Handler
        handler = Mock()
        handler.path = f"/alamat/survey-photo-batch/{self.job}-map.png"
        report = {"street": self.street, "scopeStatus": "road_unavailable",
                  "geometry": mapping(box(101.93, 2.76, 101.931, 2.761)), "households": []}
        with (patch("google_survey_jobs.survey_households", return_value=report),
              patch("google_survey_jobs.road_for", side_effect=KeyError(self.street)),
              patch("survey_selection_map.raster_for", return_value=None)):
            Handler.do_GET(handler)
        handler.serve_asset.assert_called_once()
        content, mime = handler.serve_asset.call_args.args
        self.assertEqual(mime, "image/png")
        with Image.open(BytesIO(content)) as rendered:
            colors = {rgb for _, rgb in rendered.getcolors(rendered.width * rendered.height)}
            self.assertIn((64, 199, 255), colors)
            self.assertNotIn((116, 255, 181), colors)

    def test_audited_doorway_and_sign_can_number_a_house_without_registering_an_entrance(self):
        self.confirm(0)
        pose = {"pano": "pano-3", "point": {"lng": 23, "lat": 0}, "heading": 0, "pitch": 0, "fov": 12}
        bounds = [300, 280, 340, 345]
        reading = {"reader": "ocr", "surveyRole": "detail", "marks": [
            {"literal": "20", "number": "20", "angle": [0, 0], "box": bounds, "displayPoint": {"lng": 23, "lat": 6}}]}
        detail_id = self.store.save_photo_retake(self.job, self.photos[3]["id"], pose, "optical-frame", reading)
        report = lambda: household_report(self.store, self.route)
        self.assertEqual(report()["counts"]["inferred"], 0)
        wide_id = self.photos[3]["id"]
        check = {"status": "owned", "literal": "20", "plateBox": bounds, "plateDigest": "optical-frame",
                 "wideDigest": "d-3", "wideJob": self.job, "widePhotoId": wide_id,
                 "door": {"pose": {**pose, "fov": 48}, "bounds": bounds}}
        def write_check(value):
            with self.store.write() as db:
                db.execute("INSERT OR REPLACE INTO survey_plate_contexts VALUES(?,?,?,?)", (
                    self.store.namespace, self.street, "doorway/" + frame_key({"pose": pose, "digest": "optical-frame"}), json.dumps(value)))
        write_check(check)
        result = report()
        self.assertEqual([s["number"] for s in result["households"]], ["14", "16", "18", "20"])
        self.assertEqual(result["households"][-1]["reason"], "doorway_wall_photo")
        self.assertEqual(len(result["registeredEntrances"]), 1)
        obstruction = box(21, 2, 25, 4)
        for source in ("unresolved", "house", "missing-imagery", "raw_roof"):
            with self.subTest(source=source):
                if source == "raw_roof":
                    self.route.roofs = [obstruction]
                else:
                    self.other_features = [{"geometry": mapping(obstruction), "properties": {
                        "kind": source, "id": "outside", "street": None, "rowId": "osm/row"}}]
                unclear = report()
                self.assertEqual(unclear["counts"]["inferred"], 0)
                self.assertFalse(any(s.get("suggestion") or s.get("plateLeads") for s in unclear["households"]))
                evidence, = unclear["unlocatedReadings"]
                self.assertEqual((evidence["number"], evidence["reason"]), ("20", "frontage_uncertain"))
                self.assertEqual([(p["photoId"], p["viewRole"]) for p in evidence["photos"]], [(wide_id, "wide"), (detail_id, "detail")])
                self.assertNotIn("point", evidence)
                self.other_features = []
                self.route.roofs = []
        write_check({**check, "door": {"pose": {**pose, "heading": 68}, "bounds": bounds}})
        self.assertEqual(report()["counts"]["inferred"], 0)
        for mismatch in ({"wideDigest": "unrelated-pixels"}, {"widePhotoId": self.photos[1]["id"]}):
            write_check({**check, **mismatch})
            self.assertEqual(report()["counts"]["inferred"], 0)
        write_check(check)
        self.store.save_photo_feedback(self.job, wide_id, None, "unreadable", None, "")
        self.assertEqual(report()["counts"]["inferred"], 0)

    def test_batch_recheck_respects_pause_and_charges_the_existing_job(self):
        payload = {"jobId":self.job}
        checked = Mock(side_effect=lambda store,route,spec,client,reserve: (reserve("vision"),1)[1])
        with (patch("google_survey_jobs.ledger",return_value=self.store),patch("google_survey_jobs.road_for",return_value=self.route),
              patch("google_survey_jobs.google_key",return_value="test"),patch.dict("os.environ",OPENAI_API_KEY="test"),
              patch("survey_plate_context.audit_pairs",checked)):
            self.assertEqual(audit_photo_batch(payload)["status"],"busy")
            with self.store.write() as db:
                db.execute("UPDATE jobs SET state='complete' WHERE id=?",(self.job,))
            self.store.hold(True)
            self.assertEqual(audit_photo_batch(payload)["status"],"paused")
            checked.assert_not_called()
            self.store.hold(False)
            self.assertEqual(audit_photo_batch(payload)["checked"],1)
            self.assertEqual(self.store.stats(self.job)[0]["vision"],1)

    def test_missing_street_view_is_independent_of_number_status(self):
        p = self.photos[1]
        self.store.save_photo_feedback(self.job,p["id"],None,"streetview_missing",None,"")
        s = household_report(self.store,self.route)["households"][1]
        self.assertEqual((s["status"],s["visibility"]),("pending","streetview_missing"))
        self.confirm(0); self.confirm(3)
        s = household_report(self.store,self.route)["households"][1]
        self.assertEqual((s["status"],s["visibility"],s["number"]),("inferred","streetview_missing","16"))

    def test_household_record_applies_feedback_only_to_the_reviewed_frame(self):
        original = self.photos[1]
        ref = captured_photos(self.store, self.job, records=[])[1][original["id"]]
        for digest, literal in (("different-pixels", "99"), (ref["digest"], "18")):
            review = self.store.save_photo_retake(self.job, original["id"], ref["pose"], digest, {"surveyRole": "review"})
            self.store.save_photo_feedback(self.job, review, None, "missed", literal, "")
            slot = household_report(self.store, self.route)["households"][1]
            attempt, = slot["attempts"]
            self.assertEqual(attempt["readings"], ["16" if digest != ref["digest"] else "18"])
        self.assertEqual((slot["status"], attempt["source"]), ("pending", "operator"))
        self.assertTrue(attempt["feedbackHref"].endswith(review + ".html#photo-review"))

    def test_uncertain_divider_withdraws_interpolation_even_with_both_anchors_still_present(self):
        self.confirm(0)
        self.confirm(3)
        original = household_report(self.store,self.route)
        self.features[1]["properties"]["kind"] = "unresolved"
        revised = household_report(self.store,self.route)
        self.assertEqual((revised["counts"]["verified"],revised["counts"]["inferred"],revised["counts"]["gap"]), (2,0,1))
        for index in (0,3):
            self.assertEqual(revised["households"][index]["slotId"],original["households"][index]["slotId"])
        self.assertGreater(revised["revision"], original["revision"])
        self.features[1]["properties"]["kind"] = "house"
        self.assertEqual(household_report(self.store,self.route)["counts"]["inferred"],2)

    def test_missing_imagery_crossing_the_row_holds_the_interval(self):
        self.confirm(0)
        self.confirm(3)
        missing = {"geometry": mapping(box(13, -13, 13.5, -5)), "properties": {"kind": "missing-imagery"}}
        self.features.append(missing)
        self.assertEqual(household_report(self.store, self.route)["counts"]["inferred"], 2)
        missing["geometry"] = mapping(box(13, 5, 13.5, 13))
        report = household_report(self.store, self.route)
        self.assertEqual((report["counts"]["verified"], report["counts"]["inferred"]), (2, 0))

    def test_rejecting_a_duplicate_withdraws_the_contrary_photographed_clue(self):
        self.confirm(0)
        self.confirm(3)
        pose = captured_photos(self.store, self.job, records=[])[1][self.photos[1]["id"]]["pose"]
        reading = {"reader": "ocr", "marks": [{"number": "37", "literal": "37", "angle": [0, 0], "box": [300, 275, 340, 365],
                    "displayPoint": {"lng": 11, "lat": 6}}]}
        for parent in self.photos[:2]:
            alias = self.store.save_photo_retake(self.job, parent["id"], pose, "contrary", reading)
        result = household_report(self.store, self.route)
        self.assertEqual(result["counts"]["inferred"], 0)
        self.assertEqual(result["households"][1]["plateLeads"][0]["number"], "37")
        revision = self.store.save_photo_feedback(self.job, alias, None, "missed", "47", "")["revision"]
        corrected = household_report(self.store, self.route)
        self.assertEqual(corrected["counts"]["inferred"], 0)
        self.assertEqual(corrected["households"][1]["reviewedNumbers"], ["47"])
        self.store.save_photo_feedback(self.job, alias, revision, "missed", "16", "")
        restored = household_report(self.store, self.route)
        self.assertEqual(restored["counts"]["inferred"], 2)
        self.assertNotIn("plateLeads", restored["households"][1])

    def add_paired_closeups(self):
        evidence = []
        for i, x in enumerate((20, 26)):
            heading = math.degrees(math.atan2(23 - x, 6)) % 360
            wide = {"pano": f"stereo-{i}", "point": {"lng": x, "lat": 0}, "heading": heading, "pitch": 0, "fov": 48}
            detail = {**wide, "fov": 12}
            bounds = [300, 275, 340, 365]
            door = {"pose": wide, "digest": f"wide-{i}", "bounds": bounds}
            plate = {"pose": detail, "digest": f"detail-{i}", "bounds": bounds}
            gate = {"pose": wide, "digest": door["digest"], "box": [150, 100, 490, 480]}
            wide_read = {"surveyRole": "wide", "door": bounds, "marks": []}
            self.store.save_photo_retake(self.job, self.photos[3]["id"], wide, door["digest"], wide_read)
            self.store.save_photo_retake(self.job, self.photos[3]["id"], detail, plate["digest"], {
                "surveyRole": "detail", "contextDoor": door, "firstPose": wide, "reader": "ocr",
                "marks": [{"number": "20", "literal": "20", "angle": [heading, 0], "gate": gate, "box": bounds}]})
            evidence.append({"plate": plate, "gate": gate, "innerDoor": door})
        return evidence

    def test_audit_uses_original_wide_and_excludes_duplicate_rejections_outside_selection(self):
        evidence = self.add_paired_closeups()
        for entry in evidence:
            door = entry["innerDoor"]
            replacement = {"surveyRole": "wide", "door": door["bounds"], "marks": []}
            self.store.save_photo_retake(self.job, self.photos[0]["id"], door["pose"], "new-" + door["digest"], replacement)
        spec = json.loads(self.store.get(self.job)["spec"])
        with (patch.dict("os.environ", OPENAI_API_KEY="test"),
              patch("survey_plate_context.list_map_addresses", return_value={"records": []}),
              patch("survey_plate_context.check_view", return_value=None) as inspect):
            audit_pairs(self.store, self.route, spec, Mock(), Mock())
            self.assertEqual({call.args[3]["wide"]["digest"] for call in inspect.call_args_list}, {"wide-0", "wide-1"})
            other = self.store.submit({**spec, "polygon": mapping(box(50, 50, 55, 55))})
            rejected = self.store.save_photo_retake(other, "prior", door["pose"], door["digest"], replacement)
            self.store.save_photo_feedback(other, rejected, None, "unreadable", None, "")
            inspect.reset_mock()
            self.assertEqual(audit_pairs(self.store, self.route, spec, Mock(), Mock()), 0)
            inspect.assert_not_called()

    def test_paired_closeups_and_registered_proof_depend_on_each_exact_wide_photo(self):
        self.confirm(0)
        evidence = self.add_paired_closeups()

        def last():
            report = household_report(self.store, self.route)
            return report["households"][-1], report["counts"]["inferred"]

        endpoint, inferred = last()
        self.assertEqual((endpoint["reason"], inferred, len(endpoint["photos"])), ("paired_frontage", 2, 4))
        self.other_features = [{"geometry": mapping(box(18, 2, 28, 4)), "properties": {
            "kind": "unresolved", "id": "unlabelled", "rowId": "osm/row"}}]
        self.assertEqual(last()[1], 0)
        self.other_features.clear()
        # A copy at a different permanent URL still refers to these exact pixels.
        door = evidence[-1]["innerDoor"]
        alias = self.store.save_photo_retake(self.job, self.photos[0]["id"], door["pose"], door["digest"],
                                             {"surveyRole": "wide", "door": door["bounds"], "marks": []})
        negative = self.store.save_photo_feedback(self.job, alias, None, "streetview_missing", None, "")
        self.assertEqual(last()[1], 0)
        self.records.append({"id": "stereo", "street": self.street, "houseNumber": "20", "entrance": {"lng": 23, "lat": 6},
                             "surveyProof": {"method": "google_independent_views", "evidence": evidence}})
        self.assertEqual(last()[0]["status"], "conflict")
        self.store.save_photo_feedback(self.job, alias, negative["revision"], "pending", None, "")
        endpoint, inferred = last()
        self.assertEqual((endpoint["reason"], inferred, len(endpoint["photos"])), ("google_independent_views", 2, 4))
        evidence[0]["innerDoor"] = {**evidence[0]["innerDoor"], "pose": {**evidence[0]["innerDoor"]["pose"], "pitch": 8}}
        self.assertEqual(last()[1], 0)

    def test_same_number_location_dispute_requires_later_operator_resolution(self):
        self.confirm(0)
        self.confirm(3)
        row = {"number": "20", "status": "conflict", "point": {"lng": 23, "lat": 6}}
        later = self.store.photo_feedback(self.job)[self.photos[3]["id"]]["reviewedAt"] + 1
        with self.store.write() as db:
            db.execute("UPDATE jobs SET result=?, updated=? WHERE id=?",
                       (json.dumps({"report": {"doors": [row]}}), later, self.job))
        self.assertEqual(household_report(self.store, self.route)["counts"]["inferred"], 0)
        with self.store.write() as db:
            db.execute("UPDATE jobs SET updated=? WHERE id=?", (later - 2, self.job))
        self.assertEqual(household_report(self.store, self.route)["counts"]["inferred"], 2)

    def test_frame_drift_or_different_model_reading_cannot_bind_old_plate(self):
        pose = {"pano":"one","point":{"lng":0,"lat":0},"heading":0,"pitch":0,"fov":48}
        ref = {"pose":pose,"digest":"original"}
        obs = {"ref":ref,"wide":ref,"box":[195,195,218,213],"literal":"42"}
        with Image.new("RGB",(640,640)) as photo:
            client = Mock()
            client.image.return_value = (photo,"changed")
            with patch("survey_plate_context.ask_vision") as ask:
                self.assertEqual(check_view("test",client,self.street,obs,lambda _:None)["status"],"frame_changed")
                ask.assert_not_called()
            client.image.return_value = (photo,"original")
            with patch("survey_plate_context.ask_vision", return_value={"literal":"12","doorBox":[300,300,410,600]}):
                self.assertEqual(check_view("test",client,self.street,obs,lambda _:None)["status"],"unassigned")

    def test_negative_fresh_read_is_cached_for_its_pixels_and_can_retry_the_original(self):
        pose = {"pano": "one", "point": {"lng": 0, "lat": 0}, "heading": 0, "pitch": 0, "fov": 48}
        ref = {"pose": pose, "digest": "archived"}
        obs = {"ref": ref, "wide": ref, "box": [195, 195, 218, 213], "literal": "42"}
        client = Mock()
        answer = {"literal": "42", "plateBox": [303, 302, 342, 334], "doorBox": [454, 325, 620, 667]}
        with Image.new("RGB", (640, 640)) as pixels, patch("survey_plate_context.ask_vision",
                side_effect=[{**answer, "literal": "12"}, answer]) as ask:
            client.image.return_value = pixels, "changed"
            failed = check_view("k", client, self.street, obs, Mock(), fresh=True)
            self.assertEqual(failed["status"], "changed_unassigned")
            updates = changed_rejection(obs, failed, False)
            self.assertNotIn(frame_key(ref), updates)
            self.assertIsNone(check_view("k", client, self.street, obs, Mock(), fresh=True, checked=updates))
            client.image.return_value = pixels, "archived"
            self.assertEqual(check_view("k", client, self.street, obs, Mock(), fresh=True, checked=updates)["status"], "owned")
            self.assertEqual(ask.call_count, 2)

    def test_doorway_limit_counts_failed_attempts_and_skips_unrelated_panoramas(self):
        groups, anchors = {}, []
        for n in ("14", "16", "18", "20"):
            pano = "target-" + n
            obs = {"pano": pano, "ref": {"read": {"reader": "ocr"}, "pose": {"fov": 12}},
                   "wide": {"pose": {"fov": 48}}, "box": [1, 1, 12, 12], "doorVisible": True}
            unrelated = {**obs, "pano": "other", "box": [1, 1, 81, 81]}
            groups[n] = {"other-" + n: unrelated, n: obs}
            anchors.append({"number": n, "verified": False, "photos": [{"pano": pano}]})
        report = {"households": [{"suggestion": {"anchors": anchors}}]}
        with (patch("survey_households.household_report", return_value=report),
              patch("survey_plate_context.check_view", side_effect=[VisionError(), None]) as inspect):
            result = audit_doorway_endpoints(self.store, self.route, None, groups, set(), Mock(), Mock(), "k")
        self.assertEqual(result, 0)
        self.assertEqual([call.args[3]["pano"] for call in inspect.call_args_list], ["target-14", "target-16"])

    def test_fresh_blind_read_after_frame_drift_gets_a_new_id_and_does_not_replace_old_read(self):
        photo = self.photos[0]
        ref = captured_photos(self.store,self.job,records=[])[1][photo["id"]]
        obs = {"ref":ref, "wide":ref, "photoId":photo["id"], "widePhotoId":photo["id"], "wideJob":self.job,
               "wideHref":photo["href"], "box":[195,195,218,213], "literal":"42"}
        client = Mock()
        with Image.new("RGB",(640,640)) as picture:
            client.image.return_value = picture,"fresh"
            answer = {"literal":"42","plateBox":[303,302,342,334],"doorBox":[454,325,620,667]}
            with patch("survey_plate_context.ask_vision", return_value=answer) as ask:
                reading = check_view("test",client,self.street,obs,lambda _:None,fresh=True)
                self.assertTrue(reading["frameChanged"])
                self.assertNotIn("42",ask.call_args.args[4][0]["text"].split("grid.")[1])
        changes = bind_current_frames(self.store,self.street,obs,reading)
        self.assertEqual(changes[frame_key(ref)]["status"],"replaced")
        new = self.store.photo_retakes(self.job)
        self.assertEqual(len(new),1)
        self.assertEqual((new[0]["parentPhoto"],new[0]["digest"],new[0]["read"]["marks"][0]["number"]),
                         (photo["id"],"fresh","42"))
        self.assertTrue(reading["wideHref"].endswith(new[0]["id"]+".html"))
        self.assertEqual(self.photos[0]["readings"],["14"])
