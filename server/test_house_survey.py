import json
import os
import sqlite3
import unittest
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest.mock import Mock, patch

from shapely.geometry import Polygon, mapping, shape

from address_resolver import resolve_address
from house_survey import SurveyService, assess, provider_for
from house_survey_camera import CameraView
from house_survey_fixture import FixtureSurvey, coords, normalize_box, outline, point, preview, projected_box, rectangle
from house_survey_geometry import SurveyGeometry
from house_survey_google import GoogleSurvey, SurveyError, Tile, interpret_tile, survey_tiles, world
from house_survey_http import get, post, select_houses
from house_survey_store import Interrupted, SCHEMA, SurveyStore
from import_addresses import import_registry


def fixture_provider(source):
    return FixtureSurvey if source == "fixture" else provider_for(source)


class HouseSurveyTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = SurveyStore(self.root / "survey.sqlite3", self.root / "evidence")
        self.service = SurveyService(self.store, fixture_provider)
        self.fixture = preview()

    def create(self, **options):
        return self.service.create({"requestId": "house-test-0001", "selection": self.fixture["selection"],
                                    "start": self.fixture["start"], "source": "fixture", **options})["id"]

    def complete(self, run):
        for _ in range(65):
            if not self.service.step():
                break
        report = self.store.snapshot(run)
        self.assertEqual(report["state"], "completed", report["problem"])
        return report

    def test_capture_barrier_order_early_stop_and_negative_evidence(self):
        run = self.create()
        remembered = []
        while True:
            before = self.store.snapshot(run)
            self.assertEqual(before["usage"].get("plate", 0), 0)
            if before["phase"] == "read":
                self.assertEqual(before["progress"]["captured"], 6)
                break
            self.assertTrue(self.service.step())
            after = self.store.snapshot(run)
            captured = [home for home in after["houses"] if home["captureDone"]]
            self.assertEqual([home["order"] for home in captured], list(range(1, len(captured) + 1)))
            self.assertTrue(all(home["result"] is None for home in after["houses"]))
            remembered.extend(home["shots"][0]["sha256"] for home in captured[len(remembered):])
            self.assertLessEqual(len(remembered), 6)

        result = self.complete(run)
        houses = result["houses"]
        self.assertEqual([h["result"]["plate"] for h in houses], ["12A", "14/J3", "16B", None, None, None])
        self.assertEqual([h["result"]["attempt"] for h in houses[:3]], [1, 2, 3])
        self.assertEqual([len(h["shots"]) for h in houses[:3]], [1, 2, 3])
        self.assertEqual([h["result"]["reason"] for h in houses[3:]], ["wrong_house", "no_coverage", "occluded"])
        self.assertEqual(result["gaps"][0]["issue"], "unresolved_row")
        for original, home in zip(remembered, houses, strict=True):
            first = home["shots"][0]
            self.assertEqual(original, first["sha256"])
            for shot in home["shots"]:
                if shot["filename"]:
                    self.assertEqual(sha256(self.store.photo(run, shot["filename"])).hexdigest(), shot["sha256"])
        primary = houses[0]["entrance"]["primary"]
        self.assertEqual(primary, houses[0]["entrance"]["gate"])
        self.assertNotEqual(primary, houses[0]["shots"][0]["pose"]["point"])
        self.assertAlmostEqual(primary["lat"], coords(0, 6)["lat"], places=7)
        self.assertEqual(select_houses(result, "plate=14%2FJ3")["houses"][0]["order"], 2)
        self.assertEqual(select_houses(result, "reason=no_coverage")["houses"][0]["order"], 5)
        evidence = self.root / "evidence" / run
        self.assertTrue((evidence / "plan.png").read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertIn("synthetic imagery", (evidence / "index.html").read_text(encoding="utf-8"))
        self.assertIn("合成影像", (evidence / "index.zh.html").read_text(encoding="utf-8"))
        self.assertIn("No Street View coverage", (evidence / "houses" / (houses[4]["id"] + ".html")).read_text(encoding="utf-8"))
        self.assertIn("这户门前无街景", (evidence / "houses" / (houses[4]["id"] + ".zh.html")).read_text(encoding="utf-8"))
        self.assertEqual(self.create(), run)
        self.assertEqual(self.store.snapshot(run)["usage"], result["usage"])

    def test_phase_barrier_is_enforced_at_provider_dispatch(self):
        run = self.create()
        row, worker = self.store.claim()
        with self.assertRaisesRegex(RuntimeError, "OCR cannot run"):
            self.store.dispatch(row["id"], worker, "plate")
        self.store.release(run, worker)

    def test_recheck_saved_pair_is_atomic_and_reuses_original_photos(self):
        homes = [outline(1, 0), outline(2, 9)]
        run = self.store.create("archived-gate-pair", "fixture", rectangle(-5, 4, 24, 26), coords(-5, 5),
                                plan=(homes, [], []))
        _, owner = self.store.claim()
        for seq, home in enumerate(homes, 1):
            house = home["id"]
            self.store.prepare_shot(run, owner, house, 1, "exterior", {"pano": "a"})
            self.store.save_photo(run, owner, house, 1, "jpg", b"original")
            self.store.finish_capture(run, owner, house, None)
            missed = {"reason": "ambiguous", "sharedGateWith": 3 - seq}
            self.store.finish_reading(run, owner, house, missed, None, first_round=True)
        self.store.finish_predictions(run, owner, {})
        self.store.release(run, owner, done=True)
        self.store.queue_saved_gate_check(run)
        _, owner = self.store.claim()
        a, b = [h["id"] for h in homes]
        updates = {house: {"resolution": {"status": "distinct", "attempt": 1}} for house in (a, b)}
        updates[a].update(result={"reason": "confirmed", "plate": "62", "attempt": 1,
                                  "captureSource": "native", "model": "test", "ownershipVerified": True},
                          reading={"literal": "62"}, crop=b"isolated number")
        rows = self.store.houses(run)
        with self.assertRaises(Interrupted):
            self.store.save_gate_pair(run, "stale-lease", rows, "pair-digest", updates, first_round=False)
        self.assertIsNone(self.store.snapshot(run)["houses"][0]["effective"]["plate"])
        self.store.save_gate_pair(run, owner, rows, "pair-digest", updates, first_round=False)
        self.store.finish_predictions(run, owner, {b: {"plate": "60", "anchors": []}})
        self.store.release(run, owner, done=True)
        first, second = self.store.snapshot(run)["houses"]
        self.assertEqual(first["effective"]["plate"], "62")
        self.assertEqual(self.store.zoom_photo(run, first["shots"][0]["reading"]["zoom"]["filename"]), b"isolated number")
        self.assertEqual(first["gateResult"]["reason"], "ambiguous")
        self.assertEqual(second["gateResult"]["pairChecks"][a]["input"], "pair-digest")
        self.assertEqual(second["result"]["prediction"]["plate"], "60")
        self.assertIsNone(second["effective"]["plate"])
        self.assertNotIn("sharedGateWith", second["result"])
        self.assertEqual([len(h["shots"]) for h in (first, second)], [1, 1])

    def test_retry_uses_the_next_door_view_when_the_first_does_not_show_the_opening(self):
        missed = False

        class FirstDoorObscured(FixtureSurvey):
            def openings(self, raw, context):
                nonlocal missed
                observed = super().openings(raw, context)
                if not missed:
                    missed = True
                    return {**observed, "door": None}
                return observed

        self.service.providers = lambda _source: FirstDoorObscured
        run = self.complete(self.create())
        home = run["houses"][0]
        front, alternate = home["shots"]
        self.assertEqual([shot["role"] for shot in home["shots"]], ["door", "door"])
        self.assertEqual(front["pose"]["viewAngle"], "frontal")
        self.assertAlmostEqual(front["pose"]["aim"]["lat"], coords(0, 16)["lat"], places=7)
        self.assertNotEqual(front["pose"]["pano"], alternate["pose"]["pano"])
        self.assertEqual(front["reading"]["reason"], "occluded")
        self.assertEqual(alternate["reading"]["checkedOpening"], "door")
        self.assertEqual((home["result"]["plate"], home["result"]["attempt"]), ("12A", 2))

    def test_possible_no_plate_requires_both_door_and_gate_evidence(self):
        class BlankPlateFixture(FixtureSurvey):
            def outlines(self, tile):
                outlines = super().outlines(tile)
                outlines[1]["facade"] = None
                return outlines

            def read(self, raw, context):
                self.dispatch("plate")
                return {"state": "not_visible", "box": None, "literal": None, "surface": "unknown"}

        self.service.providers = lambda _source: BlankPlateFixture
        first, second, *_ = self.complete(self.create())["houses"]
        self.assertEqual([shot["reading"]["checkedOpening"] for shot in first["shots"]], ["door", "gate"])
        self.assertEqual(first["result"]["reason"], "possible_no_plate")
        self.assertEqual(second["shots"][0]["state"], "no_station")
        self.assertIsNone(second["shots"][0]["pose"])
        self.assertEqual(second["shots"][1]["reading"]["checkedOpening"], "gate")
        self.assertEqual(second["result"]["reason"], "incomplete_views")

    def test_preview_pauses_for_the_operator_and_first_photo_reuses_the_same_plan(self):
        class LocalGoogleFixture(FixtureSurvey):
            @staticmethod
            def check_access():
                pass

        self.service.providers = lambda source: LocalGoogleFixture
        body = {"requestId": "preview-fresh-0001", "selection": self.fixture["selection"], "start": self.fixture["start"]}
        with patch.object(self.service, "configuration", return_value={"google": "ready"}):
            preview = self.service.outline_preview(body, "empty-registry")["analysis"]
            self.assertTrue(preview["previewOnly"])
            self.assertEqual(self.store.recent(), [])
            for _ in range(2):
                self.assertTrue(self.service.step())
            self.assertFalse(self.service.step())
            prepared = self.service.outline_preview(body, "empty-registry")["analysis"]
        self.assertEqual(prepared["id"], preview["id"])
        self.assertEqual(prepared["state"], "outlined")
        self.assertEqual(prepared["usage"], {"partition": 1})
        self.assertTrue(all(not home["shots"] for home in prepared["houses"]))
        started = self.service.create(body)
        self.assertEqual(started["id"], prepared["id"])
        self.assertFalse(started["previewOnly"])
        self.assertEqual(self.store.recent()[0]["id"], started["id"])
        self.assertEqual(self.service.cancel_preview(body), {"cancelled": False})
        self.assertTrue(self.service.step())
        captured = self.store.snapshot(started["id"])
        self.assertEqual(captured["usage"]["partition"], 1)
        self.assertEqual(captured["usage"]["photo"], 1)
        self.assertEqual(captured["houses"][0]["geometry"], prepared["houses"][0]["geometry"])

    def test_cancelling_a_preview_fences_new_workers_and_a_late_request(self):
        payload = {"requestId": "preview-cancel-0001", "selection": self.fixture["selection"], "start": self.fixture["start"]}
        run = self.store.create(payload["requestId"], "google", payload["selection"], payload["start"], preview=True)
        _, owner = self.store.claim()
        self.assertEqual(self.service.cancel_preview(payload), {"cancelled": True})
        with self.assertRaises(Interrupted):
            self.store.dispatch(run, owner, "partition")
        self.assertFalse(self.service.step())
        self.assertEqual(self.store.snapshot(run)["state"], "cancelled")
        self.assertEqual(self.store.recent(), [])
        late = "preview-cancel-0002"
        self.service.cancel_preview({"requestId": late})
        with self.assertRaisesRegex(SurveyError, "选区已取消"):
            self.store.create(late, "google", payload["selection"], payload["start"], preview=True)

    def test_demo_previews_clipped_licensed_buildings_without_live_calls_or_queue_writes(self):
        data = self.root / "open-buildings.geojson"
        attribution = "Google Research Open Buildings V3 (CC BY 4.0)"
        features = []
        for identity, bounds, confidence in (
            ("edge", (-8, 6, -1, 12), .93),
            ("edge-copy", (-8, 6, -1, 12), .75),
            ("same-group-a", (14, 10, 23, 20), .90),
            ("same-group-b", (22, 10, 32, 20), .90),
            ("long-building", (35, -25, 50, 24), .92),
        ):
            features.append({"type": "Feature", "id": identity, "geometry": rectangle(*bounds),
                             "properties": {"confidence": confidence}})
        data.write_text(json.dumps({"type": "FeatureCollection", "bbox": [*point(-6, 4), *point(60, 26)],
                                    "attribution": attribution, "features": features}), encoding="utf-8")
        body = {"requestId": "demo-preview-0001", "selection": self.fixture["selection"], "start": self.fixture["start"]}
        with (patch.dict(os.environ, {"ALAMAT_HOUSE_SURVEY_DEMO": "1"}),
              patch("house_survey.google_configuration", return_value="ready"),
              patch("house_survey_demo.DEMO_BUILDINGS", data),
              patch("house_survey_http.survey_service", return_value=self.service),
              patch.object(self.service, "providers", side_effect=AssertionError("demo opened imagery")),
              patch.object(self.store, "create", side_effect=AssertionError("demo queued a survey")),
              patch.object(self.store, "claim", side_effect=AssertionError("demo claimed a survey")),
              patch.object(self.store, "cancel_preview", side_effect=AssertionError("demo changed the queue"))):
            self.assertTrue(get("/api/surveys/config", "")["demo"])
            preview = post("/api/surveys/outline-preview", body)
            self.assertIn("saved", preview)
            self.assertIsNone(preview["analysis"])
            self.assertIsNone(preview["manual"])
            demo = preview["demo"]
            self.assertEqual((demo["coverage"], demo["openCount"], demo["archiveCount"]), ("partial", 0, 0))
            self.assertEqual(demo["attribution"], attribution)
            self.assertEqual(demo["houses"], [])
            self.assertEqual(demo["roofCount"], 1)
            reference, = demo["roofReferences"]
            self.assertEqual(set(reference), {"id", "geometry", "source", "confidence"})
            self.assertEqual((reference["id"], reference["source"], reference["confidence"]),
                             ("demo-edge", "open_buildings", .93))
            self.assertTrue(shape(reference["geometry"]).equals(shape(rectangle(-5, 6, -1, 12))))
            self.assertEqual(len(demo["gaps"]), 2)
            self.assertTrue(all(item["reviewRequired"] and "order" not in item for item in demo["gaps"]))
            self.assertTrue(all(shape(body["selection"]).covers(shape(item["geometry"])) for item in demo["gaps"]))
            self.assertTrue(any(item["id"] == "demo-long-building" for item in demo["gaps"]))
            archive = {"houses": [{"id": "saved-edge", "order": 1, "anchor": coords(-4, 8), "confirmedPlate": "58",
                                    "geometry": rectangle(-5, 6, -4, 12)}],
                       "gaps": [{"id": "saved-row", "issue": "unresolved_row", "geometry": rectangle(35, 4, 50, 24)}]}
            with patch("house_survey.saved_outlines", return_value=archive):
                merged = post("/api/surveys/outline-preview", body)["demo"]
            self.assertEqual((merged["archiveCount"], merged["openCount"], merged["roofCount"]), (1, 0, 1))
            self.assertEqual(merged["houses"], [{**archive["houses"][0], "source": "archive"}])
            self.assertTrue(shape(merged["roofReferences"][0]["geometry"]).equals(shape(rectangle(-4, 6, -1, 12))))
            self.assertEqual(merged["gaps"][0], {**archive["gaps"][0], "source": "archive"})
            self.assertFalse(any(item["id"] == "demo-long-building" for item in merged["gaps"]))
            inside = {"selection": rectangle(-5, 4, 12, 26), "start": body["start"]}
            self.assertEqual(post("/api/surveys/outline-preview", inside)["demo"]["coverage"], "within")
            outside = {"selection": rectangle(61, 4, 70, 26), "start": coords(62, 5)}
            self.assertIsNone(post("/api/surveys/outline-preview", outside)["demo"])
            self.assertEqual(post("/api/surveys/outline-preview/cancel", body), {"cancelled": False})
            with (patch.dict(os.environ, {"ALAMAT_GOOGLE_SURVEY_AUTHORIZED": "0", "VITE_ALAMAT_GOOGLE_PAUSED": "0"}),
                  patch("house_survey.google_configuration", return_value="authorization_pending")):
                with self.assertRaises(SurveyError) as error:
                    post("/api/surveys", body)
                self.assertEqual((error.exception.code, error.exception.status), ("authorization_pending", 409))
                self.assertFalse(self.service.step())

    def test_same_selection_can_start_a_fresh_live_run_from_demo(self):
        class GoogleFixture(FixtureSurvey):
            check_access = staticmethod(GoogleSurvey.check_access)

        settings = {"ALAMAT_HOUSE_SURVEY_DEMO": "1", "ALAMAT_GOOGLE_SURVEY_AUTHORIZED": "1",
                    "VITE_ALAMAT_GOOGLE_PAUSED": "0", "GOOGLE_MAPS_STATIC_API_KEY": "test",
                    "GOOGLE_STREET_VIEW_API_KEY": "test", "OPENAI_API_KEY": "test"}
        body = {"requestId": "demo-start-0001", "selection": self.fixture["selection"], "start": self.fixture["start"]}
        with (patch.dict(os.environ, settings),
              patch("house_survey_http.survey_service", return_value=self.service),
              patch.object(self.service, "providers", return_value=GoogleFixture)):
            self.assertEqual(get("/api/surveys/config", "")["google"], "ready")
            self.assertIsNone(post("/api/surveys/outline-preview", body)["analysis"])
            first = self.complete(post("/api/surveys", body)["id"])
            repeat = {"requestId": "demo-start-0002"}
            rerun = f"/api/surveys/{first['id']}/rerun"
            run = post(rerun, repeat)
            self.assertEqual(post(rerun, repeat)["id"], run["id"])
            self.assertNotEqual(run["id"], first["id"])
            self.assertEqual(run["phase"], "capture")
            self.assertEqual([house["geometry"] for house in run["houses"]],
                             [house["geometry"] for house in first["houses"]])
            self.assertTrue(all(not house["shots"] and house["result"] is None for house in run["houses"]))
            report = self.complete(run["id"])
            self.assertEqual(report["selection"], first["selection"])
            self.assertEqual(report["start"], first["start"])
            self.assertEqual(report["progress"], {**first["progress"], "tiles": 0})
            self.assertEqual([shot["role"] for shot in report["houses"][1]["shots"]], ["door", "gate"])
            self.assertEqual(get(f"/api/surveys/{first['id']}", ""), {**first, "revisions": [run["id"]]})

    def test_zoom_keeps_the_original_shot_and_persists_an_independent_read(self):
        run = self.complete(self.create())
        house = run["houses"][1]
        shot = house["shots"][1]
        original = shot["reading"]
        raw = self.store.photo(run["id"], shot["filename"])
        frame = CameraView(shot["pose"], ("png", raw), "Selected by OpenAI", original["box"], directed=True)
        provider = Mock(vision_model="gpt-6.2-astra")
        provider.focused_plate.return_value = ({**original, "state": "visible", "agrees": True}, raw)
        self.service.providers = lambda _source: lambda _dispatch: provider
        with patch.object(self.service, "direct_plate", return_value=(frame, raw, lambda _pose, _box: True)):
            self.service.zoom_plate(run["id"], house["id"], shot["attempt"])
        saved = self.store.snapshot(run["id"])["houses"][1]["shots"][1]
        zoom = saved["reading"]["zoom"]
        self.assertEqual({k: v for k, v in saved["reading"].items() if k != "zoom"}, original)
        self.assertEqual((zoom["reason"], zoom["literal"], zoom["model"]), ("confirmed", original["literal"], "gpt-6.2-astra"))
        self.assertEqual(self.store.zoom_photo(run["id"], zoom["filename"]), raw)
        self.assertEqual(self.store.photo(run["id"], shot["filename"]), raw)

    def test_archive_preview_returns_only_the_latest_in_scope_house_geometry_with_no_provider(self):
        ledger = self.root / "legacy.sqlite3"
        with closing(sqlite3.connect(ledger)) as db, db:
            db.execute("""CREATE TABLE survey_household_revisions (
                          namespace TEXT, street TEXT, revision INTEGER, data TEXT,
                          PRIMARY KEY(namespace,street,revision))""")
            def slot(key, x, basis="visible_walls"):
                geometry = outline(key, x)["geometry"]
                return {"slotId": str(key), "street": "Test Street", "rowId": "row-a", "branch": 0, "side": 1,
                        "station": x, "geometry": geometry, "point": coords(x, 18), "countBasis": basis,
                        "status": "pending" if basis else "gap", "photos": ["private"], "number": "123"}
            for namespace, street, revision, records in (
                ("test-archive", "Test Street", 1, [slot(4, 30)]),
                ("test-archive", "Test Street", 2, [{**slot(1, 0), "status": "verified"},
                  {**slot(2, 10), "status": "verified", "photos": []}, slot(3, 25, None), slot(5, 90)]),
                ("other-archive", "Test Street", 2, [slot(6, 40)]),
                ("test-archive", "osm:old-branch", 1, [slot(7, 50), slot(8, 60, None)]),
            ):
                db.execute("INSERT INTO survey_household_revisions VALUES (?,?,?,?)",
                           (namespace, street, revision, json.dumps({"households": records})))

        body = {"selection": self.fixture["selection"], "start": coords(60, 5)}
        with patch.dict(os.environ, {"ALAMAT_SURVEY_DB": str(ledger)}), patch.object(
            self.service, "configuration", return_value={"google": "authorization_pending"}
        ), patch.object(self.service, "providers", side_effect=AssertionError("preview opened imagery")):
            result = self.service.outline_preview(body, "test-archive")
            self.store.save_replay_review("test-archive", "2", {"status": "confirmed", "literal": "58"})
            self.store.save_replay_review("test-archive", "1", {"status": "issue", "literal": "123", "note": "与隔壁归属待核"})
            reverse = {**body, "start": coords(-5, 5)}
            reviewed = self.service.outline_preview(reverse, "test-archive")["saved"]["houses"]
        self.assertIsNone(result["analysis"])
        houses = result["saved"]["houses"]
        self.assertEqual([item["id"] for item in houses], ["saved-2", "saved-1"])
        self.assertEqual([item["order"] for item in houses], [1, 2])
        self.assertEqual(result["saved"]["streets"], ["Test Street"])
        self.assertEqual(set(houses[0]), {"id", "order", "geometry", "anchor", "confirmedPlate"})
        self.assertEqual([house["confirmedPlate"] for house in houses], [None, "123"])
        self.assertEqual([(house["id"], house["confirmedPlate"]) for house in reviewed], [("saved-1", None), ("saved-2", "58")])
        self.assertEqual([item["issue"] for item in result["saved"]["gaps"]], ["unresolved_row"])
        self.assertFalse(self.service.step())

    def test_archive_clips_edge_homes_and_keeps_conflicting_claims_out_of_house_count(self):
        def slot(key, street, bounds, x):
            return {"slotId": key, "street": street, "rowId": street, "branch": 0, "side": 1, "station": x,
                    "geometry": rectangle(*bounds), "point": coords(x, 18), "countBasis": "visible_walls"}

        edge_home = slot("edge", "Edge Road", (-8, 8, -2, 24), -4)
        disputed = [slot("first", "Disputed Road", (5, 6, 13, 24), 9),
                    slot("second", "Disputed Road", (11, 6, 20, 24), 15),
                    slot("third", "Parallel Road", (18, 6, 27, 24), 23)]
        ledger = self.root / "overlapping.sqlite3"
        with closing(sqlite3.connect(ledger)) as db, db:
            db.execute("CREATE TABLE survey_household_revisions (namespace, street, revision, data)")
            for name, records in (
                ("Disputed Road", disputed[:2]),
                ("Edge Road", [edge_home]),
                ("Exact Duplicate Road", [slot("copy", "Exact Duplicate Road", (-8, 8, -2, 24), -3)]),
                ("Parallel Road", [disputed[-1], slot("clear", "Parallel Road", (30, 6, 37, 24), 33)]),
            ):
                db.execute("INSERT INTO survey_household_revisions VALUES (?,?,?,?)",
                           ("review-test", name, 1, json.dumps({"households": records})))
        body = {"selection": self.fixture["selection"], "start": self.fixture["start"]}
        notched = Polygon([point(x, y) for x, y in
                           [(-6, 4), (1, 4), (1, 26), (-6, 26), (-6, 16), (-1, 16), (-1, 13), (-6, 13)]])
        notched_body = {"selection": mapping(notched), "start": coords(-6, 4)}
        with patch.dict(os.environ, {"ALAMAT_SURVEY_DB": str(ledger)}):
            saved = self.service.outline_preview(body, "review-test")["saved"]
            narrow = self.service.outline_preview(notched_body, "review-test")["saved"]
        self.assertEqual(saved["streets"], ["Edge Road", "Parallel Road"])
        self.assertEqual([item["id"] for item in saved["houses"]], ["saved-edge", "saved-clear"])
        self.assertEqual([item["order"] for item in saved["houses"]], [1, 2])
        area = shape(body["selection"])
        edge = shape(saved["houses"][0]["geometry"])
        self.assertTrue(edge.equals(area.intersection(shape(edge_home["geometry"]))))
        gap, = saved["gaps"]
        self.assertTrue(gap["reviewRequired"])
        self.assertEqual(gap["issue"], "unresolved_row")
        self.assertTrue(all(shape(gap["geometry"]).covers(shape(record["geometry"])) for record in disputed))
        single, = narrow["houses"]
        clipped = shape(single["geometry"])
        self.assertEqual(clipped.geom_type, "MultiPolygon")
        self.assertEqual(len(clipped.geoms), 2)
        self.assertTrue(clipped.equals(notched.intersection(shape(edge_home["geometry"]))))
        self.assertEqual(single["anchor"], edge_home["point"])
        self.assertFalse(self.service.step())

    def test_disputed_archived_row_appears_as_one_review_range_without_house_numbers(self):
        ledger = self.root / "disputed.sqlite3"
        records = [
            {"geometry": outline(1, 0)["geometry"], "rowId": "disputed-row", "countBasis": "visible_walls"},
            {"geometry": outline(2, 9)["geometry"], "rowId": "disputed-row", "status": "gap"},
        ]
        with closing(sqlite3.connect(ledger)) as db, db:
            db.execute("CREATE TABLE survey_household_revisions (namespace, street, revision, data)")
            db.execute("INSERT INTO survey_household_revisions VALUES (?,?,?,?)",
                       ("review-test", "Test Street", 1, json.dumps({"households": records})))
        with patch.dict(os.environ, {"ALAMAT_SURVEY_DB": str(ledger)}), patch(
            "house_survey_preview.outline_corrections",
            return_value={"street": "", "outlines": {}, "rejectedRows": {"disputed-row": "Operator review"}},
        ):
            body = {"selection": self.fixture["selection"], "start": self.fixture["start"]}
            saved = self.service.outline_preview(body, "review-test")["saved"]
        self.assertEqual(saved["houses"], [])
        self.assertEqual(saved["streets"], [])
        gap, = saved["gaps"]
        self.assertTrue(gap["reviewRequired"])
        self.assertTrue(shape(gap["geometry"]).covers(shape(records[0]["geometry"])))

    def test_user_dividers_are_previewed_and_restored_without_starting_a_survey(self):
        body = {"selection": self.fixture["selection"], "start": self.fixture["start"],
                "dividers": [[list(point(15, 4)), list(point(15, 26))]]}
        result = self.service.divide_preview(body)
        self.assertEqual([item["order"] for item in result["houses"]], [1, 2])
        left, right = [shape(item["geometry"]) for item in result["houses"]]
        geo = SurveyGeometry(shape(body["selection"]))
        self.assertLess(geo.local(geo.area.symmetric_difference(left.union(right))).area, .01)
        self.assertLess(geo.local(left.intersection(right)).area, .01)
        with patch.object(self.service, "configuration", return_value={"google": "authorization_pending"}):
            self.assertEqual(self.service.outline_preview(body, "test-no-registry")["manual"], result)
        self.assertFalse(self.service.step())
        with self.assertRaises(ValueError):
            self.service.divide_preview({**body, "dividers": [[list(point(15, 4)), list(point(25, 4))]]})

    def test_recovery_uses_the_original_capture_after_geometry_failure(self):
        class FaultyGeometry(FixtureSurvey):
            def openings(self, raw, context):
                raise SurveyError("fixture_interruption", "模拟视觉暂时错误。", 503)

        self.service.providers = lambda source: FaultyGeometry
        run = self.create()
        for _ in range(3):
            self.service.step()
        paused = self.store.snapshot(run)
        self.assertEqual(paused["state"], "paused")
        self.assertEqual(paused["phase"], "capture")
        first = paused["houses"][0]["shots"][0]
        self.assertEqual(first["state"], "captured")
        self.assertEqual(paused["usage"]["photo"], 1)
        self.assertEqual(paused["progress"]["captured"], 0)
        self.service = SurveyService(SurveyStore(self.store.path, self.store.evidence), fixture_provider)
        self.service.control(run, {"action": "resume"})
        self.service.step()
        after = self.store.snapshot(run)
        self.assertEqual(after["usage"]["photo"], 1)
        self.assertEqual(after["progress"]["captured"], 1)
        self.assertEqual(after["houses"][0]["shots"][0]["sha256"], first["sha256"])
        self.complete(run)

    def test_worker_reclaims_an_expired_lease(self):
        run = self.create()
        _, owner = self.store.claim()
        self.assertFalse(self.service.step())
        with self.store.write() as db:
            db.execute("UPDATE survey_runs SET lease_until=? WHERE id=?", (time() - 1, run))
        self.assertTrue(self.service.step())
        self.store.release(run, owner, done=True)
        self.assertNotEqual(self.store.snapshot(run)["state"], "completed")
        self.complete(run)

    def test_guard_rejects_distant_back_lane_and_neighbor_cameras(self):
        geo = SurveyGeometry(shape(self.fixture["selection"]))
        home = outline(1, 0)
        stops = [{"pano": name, "point": coords(x, y)} for name, x, y in (
            ("good", 0, -1), ("next_house", 10, 0), ("back", 0, 21), ("other_lane", 0, -5), ("far", 45, 0))]
        result = geo.cameras(home, stops, [geo.polygon(outline(2, 9))])
        self.assertEqual([stop["pano"] for stop in result], ["good"])

    def test_outline_edit_creates_a_separate_revision_with_only_changed_homes(self):
        parent = self.complete(self.create())
        marker = parent["gaps"][0]
        edited = self.service.revise(parent["id"], {"requestId": "fixture-split-test-01", "mode": "split",
            "houseIds": [marker["id"]], "line": [point(60.5, 4), point(60.5, 26)]})
        revised = self.complete(edited["id"])
        self.assertEqual(revised["parentId"], parent["id"])
        self.assertEqual(revised["progress"]["total"], 2)
        self.assertEqual(revised["houses"][1]["entrance"]["gate"], None)
        self.assertEqual(revised["houses"][1]["entrance"]["primary"], revised["houses"][1]["entrance"]["door"])
        self.assertEqual(self.store.snapshot(parent["id"]), {**parent, "revisions": [revised["id"]]})

    def test_mock_sources_cannot_opt_into_google_with_the_legacy_flags(self):
        with patch.dict(os.environ, {"ALAMAT_GOOGLE_SURVEY_AUTHORIZED": "0", "ALAMAT_DEMO_STREET_VISION": "1"}):
            with self.assertRaises(SurveyError) as error:
                self.create(source="google")
        self.assertEqual(error.exception.code, "authorization_pending")
        self.assertEqual(self.store.recent(), [])

    def test_google_pause_blocks_live_and_legacy_dispatch_despite_configured_keys(self):
        from google_survey_capture import StreetClient, SurveyPause

        with patch.dict(os.environ, {"VITE_ALAMAT_GOOGLE_PAUSED": "1", "ALAMAT_GOOGLE_SURVEY_AUTHORIZED": "1",
                "GOOGLE_MAPS_STATIC_API_KEY": "fake", "GOOGLE_STREET_VIEW_API_KEY": "fake", "OPENAI_API_KEY": "fake"}), \
                patch("google_survey_capture.urlopen") as fetch:
            with self.assertRaises(SurveyError) as queued:
                self.create(source="google")
            self.assertEqual(queued.exception.code, "google_paused")
            with self.assertRaisesRegex(SurveyPause, "google_paused"):
                StreetClient(lambda kind: self.fail("Unexpected paid dispatch")).metadata("2.75,101.92")
        fetch.assert_not_called()
        self.assertEqual(self.store.recent(), [])

    def test_registry_reads_only_the_latest_operator_verified_entrance(self):
        class GoogleFixture(FixtureSurvey):
            @staticmethod
            def check_access():
                pass

        self.service.providers = lambda source: GoogleFixture
        registry = self.root / "registry.sqlite3"
        import_registry({"coverage": {"locality": "Taman Simulasi", "postcode": "70300"},
                         "streets": [{"name": "Jalan Simulasi 3"}], "addresses": []}, registry)
        address = {"address": "12A Jalan Simulasi 3, Taman Simulasi, 70300", "countryCode": "MY"}
        with patch.dict(os.environ, {"ALAMAT_ADDRESS_DB": str(registry), "ALAMAT_HOUSE_SURVEY_DB": str(self.store.path)}):
            run = self.complete(self.create(source="google"))
            house = run["houses"][0]
            self.assertEqual(resolve_address(address, registry)["status"], "not_found")
            verified = self.service.review(run["id"], house["id"], {"action": "correct", "point": house["entrance"]["gate"],
                "surface": "gate", "street": "Jalan Simulasi 3", "postcode": "70300", "note": "<script>wrong</script>"})
            self.assertEqual(verified["registry"]["status"], "published")
            self.assertEqual(resolve_address(address, registry)["status"], "resolved")
            review = verified["run"]["houses"][0]["reviews"][0]
            path = self.store.evidence / run["id"] / "houses" / (house["id"] + ".html")
            report = path.read_text()
            self.assertNotIn("<script>wrong</script>", report)
            self.assertIn("&lt;script&gt;wrong&lt;/script&gt;", report)
            rejected = self.service.review(run["id"], house["id"], {"action": "rejected", "reviewId": review["id"]})
            self.assertEqual(len(rejected["run"]["houses"][0]["reviews"]), 2)
            self.assertEqual(resolve_address(address, registry)["status"], "needs_verification")
            self.assertEqual(select_houses(rejected["run"], "plate=12A")["houses"], [])
            self.assertEqual(self.store.snapshot(run["id"])["houses"][0]["result"]["plate"], "12A")

    def test_partition_streams_clipped_checkpoints_before_publishing_houses(self):
        area = shape(rectangle(-2, 4, 72, 26))
        start = coords(-2, 5)
        run = self.store.create("partition-feedback", "google", mapping(area), start)
        grid = survey_tiles(area)
        self.assertGreater(len(grid), 1)
        initial = self.store.snapshot(run)
        self.assertEqual(initial["partition"]["total"], len(grid))
        self.assertEqual(initial["partition"]["outlines"], [])
        self.assertTrue(shape(initial["partition"]["nextArea"]).equals(grid[0].core().intersection(area)))

        _, owner = self.store.claim()
        gaps = [
            {"id": "straddles", "geometry": rectangle(38, 18, 42, 32), "issue": "unresolved_row"},
            {"id": "neighbor", "geometry": rectangle(45, 25.8, 50, 40), "issue": "uncertain_outline"},
            {"id": "tile-edge", "geometry": rectangle(60, 25.8, 65, 40), "issue": "satellite_gap"},
        ]
        self.store.save_tile(run, owner, 0, [outline(1, 0), outline(2, -45), *gaps])
        partial = self.store.snapshot(run)
        self.assertEqual((partial["progress"]["tiles"], partial["houses"], partial["gaps"]), (1, [], []))
        outlines = partial["partition"]["outlines"]
        self.assertCountEqual([o["issue"] for o in outlines], [None, "unresolved_row", "satellite_gap"])
        self.assertTrue(all(area.covers(shape(o["geometry"])) and "order" not in o for o in outlines))
        self.assertEqual(partial["partition"], self.store.snapshot(run)["partition"])
        self.store.release(run, owner)
        self.store.control(run, "pause")
        self.assertEqual(self.store.snapshot(run)["partition"], partial["partition"])
        self.store.control(run, "resume")
        _, owner = self.store.claim()
        for seq in range(1, len(grid)):
            self.store.save_tile(run, owner, seq, [])
        self.assertIsNone(self.store.snapshot(run)["partition"]["nextArea"])
        self.store.plan(run, owner, SurveyGeometry(area).plan([outline(1, 0), *gaps], start))
        final = self.store.snapshot(run)
        self.assertCountEqual([g["id"] for g in final["gaps"]], ["straddles", "tile-edge"])
        self.assertTrue(all(area.covers(shape(g["geometry"])) for g in final["gaps"]))
        self.assertCountEqual([g["id"] for g in self.store.snapshot(run, original_gaps=True)["gaps"]],
                              [g["id"] for g in gaps])
        self.assertNotIn("partition", final)
        self.assertEqual([(h["order"], h["id"]) for h in final["houses"]], [(1, outline(1, 0)["id"])])

    def test_real_provider_tile_geometry_is_georeferenced(self):
        center = coords(0, 0)
        tile = Tile(*world(center["lng"], center["lat"]))
        homes = interpret_tile(tile, {"coverage": "usable", "homes": [{
            "polygon": [[288, 198], [352, 198], [352, 294], [288, 294]], "roofPoint": [320, 224],
            "road": [[250, 320], [397, 320]], "gateEdge": [[288, 294], [352, 294]],
            "doorEdge": [[288, 256], [352, 256]], "issue": None,
        }]})
        area = shape(rectangle(-15, -12, 15, 25))
        geo = SurveyGeometry(area)
        accepted, gaps, _ = geo.plan(homes, coords(-14, 3))
        self.assertEqual((len(accepted), gaps), (1, []))
        self.assertTrue(survey_tiles(area))

    def test_public_entrypoints_expose_only_google_and_use_its_exact_camera(self):
        archived = self.complete(self.create())
        with patch("house_survey_http.survey_service", return_value=self.service):
            self.assertNotIn("fixture", get("/api/surveys/config", ""))
            self.assertEqual(get("/api/surveys", "")["surveys"], [])
            for source in ("kartaview", "panoramax", "fixture", "outdoor"):
                with self.assertRaises(SurveyError):
                    post("/api/surveys", {"source": source})
            with self.assertRaises(SurveyError):
                get("/api/surveys/" + archived["id"], "")
        fixture = GoogleSurvey.__new__(GoogleSurvey)
        fixture.street_key = "test"
        sample = coords(0, 0)
        with patch.object(fixture, "request", return_value=json.dumps({
                "status": "OK", "pano_id": "specific", "location": coords(4, -1)})) as request:
            station = fixture.metadata(sample)
        self.assertEqual(station["point"], coords(4, -1))
        self.assertEqual(request.call_args.args[2], {"location": f"{sample['lat']},{sample['lng']}", "radius": 9, "source": "google"})

    def test_camera_on_next_frontage_and_sign_straddling_shared_post_are_excluded(self):
        geo = SurveyGeometry(shape(self.fixture["selection"]))
        home = outline(1, 0)
        adjacent = {"pano": "neighbor", "point": coords(5.2, -1.8)}
        good = {"pano": "good", "point": coords(0, -1.8)}
        allowed, rejected = geo.camera_search(home, [good, adjacent], [])
        self.assertEqual(allowed, [good])
        self.assertEqual(rejected[0]["reason"], "outside_frontage")
        short = {**home, "road": [point(-4.5, 0), point(4.5, 0)]}
        self.assertEqual(geo.cameras(short, [adjacent], []), [])
        pose = geo.shot(home, good, "gate")
        mark = normalize_box(projected_box(pose, 4.0, 6, 1.4, 1.2, .4))
        raw = {"box": mark, "surface": "gate", "literal": "72", "state": "visible", "agrees": True}
        read = assess(geo, home, {"pose": json.dumps(pose), "role": "gate"}, raw, [], {"targetVisible": True})
        self.assertNotEqual(read["reason"], "confirmed")

    def test_conflicting_tile_outlines_keep_the_entire_disputed_patch_editable(self):
        geo = SurveyGeometry(shape(self.fixture["selection"]))
        one = outline(1, 0)
        shifted = outline(2, 3)
        separate = outline(3, 20)
        homes, gaps, _ = geo.plan([one, {**one, "id": "c" * 32}, shifted, separate], self.fixture["start"])
        self.assertEqual([h["id"] for h in homes], [separate["id"]])
        self.assertEqual(len(gaps), 1)
        self.assertTrue(shape(gaps[0]["geometry"]).covers(shape(one["geometry"]).union(shape(shifted["geometry"]))))

    def test_resolved_row_survives_a_duplicate_unsplit_outline_from_an_adjacent_tile(self):
        geo = SurveyGeometry(shape(self.fixture["selection"]))
        start = self.fixture["start"]
        units = [{**outline(index, offset), "refinedRow": "tile-1-row-1"} for index, offset in ((1, 0), (2, 9))]
        row = {"geometry": rectangle(-4.5, 6, 13.5, 24), "issue": "unresolved_row"}
        homes, gaps, _ = geo.plan([row, *units], start)
        self.assertEqual([home["id"] for home in homes], [unit["id"] for unit in units])
        self.assertEqual(gaps, [])

        longer_row = {**row, "geometry": rectangle(-4.5, 6, 22.5, 24)}
        homes, gaps, _ = geo.plan([longer_row, *units], start)
        self.assertEqual(homes, [])
        self.assertEqual(gaps[0]["issue"], "unresolved_row")
        self.assertTrue(shape(gaps[0]["geometry"]).equals(shape(longer_row["geometry"])))

    def test_third_closeup_can_use_the_marker_from_the_first_photo(self):
        geo = SurveyGeometry(shape(self.fixture["selection"]))
        home, stop = outline(1, 0), {"pano": "front", "point": coords(0, -1.8)}
        door, gate = geo.shot(home, stop, "door"), geo.shot(home, stop, "gate")
        tried = [({"seq": 1, "pose": json.dumps(door), "state": "captured"},
                  {"reason": "unreadable", "belongs": True, "box": [500, 460, 550, 495]}),
                 ({"seq": 2, "pose": json.dumps(gate), "state": "captured"}, {"reason": "not_visible"})]
        role, _, basis, reason = self.service.followup(geo, home, tried, gate, [])
        self.assertEqual((role, basis, reason), ("detail", 1, "unreadable"))

    def test_edit_during_first_pass_keeps_order_and_versions_and_extends_barrier(self):
        run = self.create()
        for _ in range(3):
            self.service.step()
        before = self.store.snapshot(run)
        original = before["houses"][0]["shots"][0]
        pending = before["houses"][1]
        change = {"requestId": "pending-replace-01", "mode": "replace", "houseIds": [pending["id"]],
                  "geometry": pending["geometry"], "outlineEpoch": before["outlineEpoch"]}
        changed = self.service.revise(run, change)
        self.assertEqual(changed["id"], run)
        self.assertEqual(self.service.revise(run, change)["outlineEpoch"], 2)
        with self.assertRaises(SurveyError):
            self.service.revise(run, {**change, "requestId": "stale-replace-02"})
        self.service.revise(run, {"requestId": "pending-split-0002", "mode": "split", "houseIds": [before["gaps"][0]["id"]],
                                  "line": [point(60.5, 4), point(60.5, 26)]})
        while self.store.snapshot(run)["phase"] == "capture":
            self.assertNotIn("plate", self.store.snapshot(run)["usage"])
            self.service.step()
        after = self.complete(run)
        self.assertEqual(after["progress"]["captured"], 8)
        self.assertEqual(after["houses"][0]["shots"][0]["sha256"], original["sha256"])
        revised = next(h for h in after["houses"] if h["id"] == pending["id"])
        self.assertEqual({s["outlineVersion"] for s in revised["shots"]}, {2})
        self.assertEqual(revised["shots"][1]["trigger"], "not_visible")
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM survey_outlines WHERE run=? AND house=?", (run, pending["id"])).fetchone()[0], 2)

    def test_revision_for_already_captured_house_waits_for_parent(self):
        run = self.create()
        for _ in range(3):
            self.service.step()
        parent = self.store.snapshot(run)
        home = parent["houses"][0]
        child = self.service.revise(run, {"requestId": "child-replace-0001", "mode": "replace", "houseIds": [home["id"]],
                                          "geometry": home["geometry"]})["id"]
        self.service.control(run, {"action": "pause"})
        self.assertFalse(self.service.step())
        self.assertEqual(self.store.snapshot(child)["usage"], {})
        self.service.control(run, {"action": "resume"})
        self.complete(run)
        changed = self.complete(child)["houses"]
        self.assertEqual([(h["id"], h["outlineVersion"]) for h in changed], [(home["id"], 2)])

    def test_query_and_report_distinguish_unreadable_plate_from_verified_gate(self):
        run = self.complete(self.create())
        self.assertEqual(len(select_houses(run, "plateStatus=unresolved&reviewStatus=pending")["houses"]), 3)
        home = run["houses"][-1]
        self.assertIsNotNone(home["entrance"]["gate"])
        changed = self.service.review(run["id"], home["id"], {"action": "located", "attempt": 1,
                                      "point": home["entrance"]["gate"], "surface": "gate"})["run"]
        selected, = select_houses(changed, "plateStatus=unresolved&reviewStatus=reviewed&reason=occluded")["houses"]
        self.assertEqual(selected["effective"]["entranceStatus"], "verified")
        self.assertIsNone(selected["effective"]["plate"])
        rejected = self.service.review(run["id"], home["id"], {"action": "unreadable", "reason": "not_visible",
                                       "reviewId": selected["reviews"][-1]["id"]})["run"]
        record, = select_houses(rejected, "reason=not_visible&reviewStatus=unreadable")["houses"]
        self.assertEqual(record["effective"]["primary"], home["entrance"]["gate"])
        self.assertEqual(record["result"]["reason"], "occluded")
        self.assertIn("Reason for another capture", (self.store.evidence / run["id"] / "houses" / (home["id"] + ".html")).read_text(encoding="utf-8"))

    def test_v1_database_migration_archives_and_reopens_without_losing_evidence(self):
        path = self.root / "old.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.executescript(SCHEMA.split("CREATE TABLE IF NOT EXISTS survey_outlines")[0])
            db.execute("""INSERT INTO survey_runs(id,nonce,spec,source,area,start,created,updated)
                          VALUES('old','previous-run','{}','google','{}','{}',0,0)""")
            db.execute("INSERT INTO survey_houses(run,id,seq,target) VALUES('old','house',1,'{}')")
            db.commit()
        migrated = SurveyStore(path, self.store.evidence)
        with closing(migrated.connect()) as db:
            self.assertEqual(tuple(db.execute("SELECT house,version FROM survey_outlines").fetchone()), ("house", 1))
        with closing(sqlite3.connect(path.with_suffix(".v1.sqlite3"))) as archive:
            self.assertEqual(archive.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertEqual(archive.execute("SELECT count(*) FROM survey_houses").fetchone()[0], 1)
        self.assertEqual(SurveyStore(path).attempt_limit(), 3)

    def test_pilot_policy_applies_only_to_new_batches(self):
        first = self.create()
        with closing(self.store.connect()) as db, db:
            db.execute("UPDATE survey_policy SET attempt_limit=2")
        second = self.create(requestId="new-policy-second")
        self.assertEqual(self.store.snapshot(first)["attemptLimit"], 3)
        self.service.control(first, {"action": "pause"})
        result = self.complete(second)
        self.assertEqual(result["attemptLimit"], 2)
        home = result["houses"][2]
        self.assertEqual((len(home["shots"]), home["result"]["plate"]), (2, None))


if __name__ == "__main__":
    unittest.main()
