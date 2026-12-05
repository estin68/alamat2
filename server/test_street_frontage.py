import json
import math
import unittest
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import patch

from shapely.geometry import MultiLineString, Point, box, mapping

from google_selection_scan import photograph, pose_id, refine_frontage
from frontage_row_scan import centered_detail, on_same_post, opening_reference, remaining_refocus, scan_row
from google_survey_capture import azimuth, make_pose, ray_pixel
from google_survey_jobs import evidence, snapshot
from street_frontage import StreetFrontages, group_row_frontages, house_rows, prepare_range, scope
from street_survey import common_threshold
from survey_ledger import Ledger, SurveyPause


def house(key, outline, **properties):
    return {"type": "Feature", "geometry": mapping(outline), "properties": {
        "kind": "house", "id": key, "candidateId": key, "rowId": "row", "estimated": True, **properties,
    }}


def street_range(features):
    return {"street": "Test Street", "postcode": "70200", "locality": "Test Locality",
            "boundary": mapping(box(0, -20, 25, 20)), "geometry": {"features": features}}


class StreetFrontageTest(unittest.TestCase):
    def setUp(self):
        self.route = SimpleNamespace(street="Test Street", road=MultiLineString([[(0, 0), (25, 0)]]),
                                     project=lambda x, y: (x, y), point=lambda pose: Point(*pose["point"].values()))

    def test_completed_frontage_reopens_current_pins_and_retires_old_evidence_links(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)
            store = Ledger(path / "survey.sqlite3", path / "registry.sqlite3")
            features = [house("a", box(1, 5, 8, 11)), house("b", box(9, 5, 16, 11))]
            spec = {"kind": "frontage", "street": self.route.street, "postcode": "70200", "revision": "one",
                    "range": street_range(features)}
            job = store.submit(spec)
            capture = {"digest": "old", "pose": {"pano": "one", "point": {"lng": 4, "lat": 0}, "heading": 0, "pitch": 0, "fov": 42}}
            alternate = {"digest": "second", "pose": {**capture["pose"], "pano": "two"}}
            a = {"candidateId": "a", "number": "14", "literal": "14", "status": "verified", "addressId": "withdrawn",
                 "point": {"lng": 4, "lat": 6}, "evidence": [{"plate": capture}, {"plate": alternate}], "reading": capture, "evidenceId": "old-a"}
            b = {**a, "candidateId": "b", "number": "16", "literal": "16", "status": "reused", "addressId": "replacement",
                 "point": {"lng": 12, "lat": 6}, "evidenceId": "old-b"}
            result = {"houses": [a, b], "clues": [], "unassigned": []}
            with store.write() as db:
                db.execute("UPDATE jobs SET state='complete',result=? WHERE id=?", (json.dumps(result), job))
            current = {"id": "replacement", "houseNumber": "16", "street": self.route.street, "entrance": {"lng": 13, "lat": 6}}
            with (patch("google_survey_jobs.list_map_addresses", return_value={"records": [current]}),
                  patch("google_survey_jobs.ledger", return_value=store), patch("google_survey_jobs.road_for", return_value=self.route),
                  patch("google_survey_jobs.archived_frame_current", side_effect=lambda _, __, frame: frame == alternate),
                  patch("google_survey_jobs.google_ready", side_effect=AssertionError("Retired evidence initiated a download"))):
                viewed = snapshot(store, job)["result"]
                self.assertEqual(viewed["houses"][0], {"candidateId": "a", "status": "pending"})
                self.assertEqual((viewed["houses"][1]["point"], viewed["houses"][1]["evidence"]), (current["entrance"], []))
                self.assertNotIn("evidenceId", viewed["houses"][1])
                self.assertEqual(viewed["unassigned"], ["14"])
                self.assertEqual((viewed["clues"][0]["status"], viewed["clues"][0]["reading"]), ("read", alternate))
                for key in ("a", "b"):
                    self.assertEqual(evidence({"jobId": job, "candidateId": key, "evidenceId": "old-" + key})["status"], "unavailable")
                current["entrance"] = {"lng": 4, "lat": 6}
                self.assertEqual(snapshot(store, job)["result"]["houses"][1]["status"], "pending")
            self.assertEqual(json.loads(store.get(job)["result"]), result)

    def test_existing_footprint_replaces_multiple_fragments(self):
        result = street_range([house("a", box(1, 5, 4, 11)), house("b", box(4, 5, 9, 11)),
                               house("neighbor", box(9, 5, 16, 11))])
        store = SimpleNamespace(namespace="unused", identity=lambda spec: "job")
        record = {"id": "address", "postcode": "70200", "approachStreet": self.route.street,
                  "footprint": mapping(box(1, 5, 9, 11))}
        with patch.object(store, "get", create=True, side_effect=ValueError), patch(
                "street_frontage.list_map_addresses", return_value={"records": [record]}):
            result = prepare_range(result, self.route, store)
        ids = [feature["properties"]["candidateId"] for feature in result["geometry"]["features"]]
        self.assertEqual(ids, ["saved/address", "neighbor"])
        self.assertEqual(result["totals"], {"mapped": 1, "estimated": 1, "unresolved": 0})
        self.assertEqual(scope(result)["revision"], result["rangeRevision"])

    def test_anon_roof_fragments_create_one_target_per_supported_street_face(self):
        road = MultiLineString([[(0, 0), (80, 0)]])
        route = SimpleNamespace(street="Another road", road=road, project=lambda x,y: (x,y),
                                coordinate=lambda p: {"lng": p.x, "lat": p.y},
                                point=lambda pose: Point(*pose["point"].values()),
                                outlines=[box(4, 5, 17, 22), box(17, 6, 30, 25), box(30, 4, 37, 13),
                                          box(21, 2, 26, 5), box(40, 5, 48, 20)])
        pieces = [house(str(i), box(3 + 5*i, 5, 8 + 5*i, 21)) for i in range(7)]
        row = {"span": [0, 2, 38], "side": 1}
        grouped = group_row_frontages(pieces, route, row)
        self.assertEqual(len(grouped), 3)
        frontages = StreetFrontages(route, {"range": street_range(grouped)}, {})
        self.assertEqual(sum(map(len, frontages.targets.values())), 3)
        self.assertEqual(sorted(round(w.length) for w in frontages.faces.values()), [7, 13, 13])
        self.assertTrue(all("number" not in f["properties"] for f in grouped))

    def test_competing_front_walls_do_not_collapse_to_one_house(self):
        route = SimpleNamespace(street="Conflict", road=self.route.road, project=self.route.project,
                                outlines=[box(1, 4, 13, 14), box(3, 11, 15, 23)])
        fragments = [house("left", box(1, 4, 7, 22)), house("right", box(7, 4, 14, 22))]
        self.assertEqual(group_row_frontages(fragments, route, {"span": [0,0,20], "side": 1}), fragments)

    def test_readable_frontages_use_two_views_each_and_resume_spends_nothing(self):
        route = self.route
        route.coordinate = lambda p: {"lng": p.x, "lat": p.y}
        route.boundary = box(-5, -10, 35, 25)
        row = {"span": [0, 0, 25], "side": 1}
        street = StreetFrontages(route, {"range": street_range([
            house(str(n), box(n, 5, n+6, 15), frontWall=[route.coordinate(Point(n,5)),
                                                          route.coordinate(Point(n+6,5))])
            for n in (2,9,16)])}, {})
        poses = {}
        def capture(state, key, role, pose, street_name, client, **kwargs):
            poses.setdefault(key, []).append(role)
            shot = {"targetId": key, "mode": role, "pose": pose, "read": {"marks": [{"number": key}]}}
            state["shots"][key + "/" + role] = shot
            return shot
        state = {}
        with patch("frontage_row_scan.row_camera", return_value={"pano":"a","point":{"lng":8,"lat":0}}), \
                patch("frontage_row_scan.second_pose", return_value=({"pano":"b"}, None)), \
                patch("frontage_row_scan.record_view", side_effect=capture), \
                patch("frontage_row_scan.evaluate", return_value=([], [])), \
                patch("frontage_row_scan.segment_report"):
            for _ in range(2):
                scan_row(route, row, state, None, lambda _: None, lambda: None, street)
        self.assertEqual(list(poses.values()), [["first","confirm"]]*3)

    def test_unreadable_photo_with_no_plate_never_triggers_a_second_camera(self):
        route = self.route
        route.coordinate = lambda p: {"lng": p.x, "lat":p.y}
        route.boundary = box(-5, -10, 35, 25)
        street = StreetFrontages(route, {"range": street_range([house("home",box(2,5,9,13))])}, {})
        state = {"shots": {"home/first": {"targetId": "home", "read":{"marks":[]}, "pose":{"pano":"a"}}}}
        with patch("frontage_row_scan.row_camera", return_value={"pano":"a","point":{"lng":6,"lat":0}}), \
                patch("frontage_row_scan.second_pose") as second, patch("frontage_row_scan.record_view") as capture, \
                patch("frontage_row_scan.evaluate", return_value=([], [])), patch("frontage_row_scan.segment_report"):
            scan_row(route, {"span":[0,0,25],"side":1}, state, None, lambda _: None, lambda:None, street)
        second.assert_not_called()
        capture.assert_not_called()

    def test_refocused_plaque_on_one_jamb_cannot_claim_the_other_post(self):
        gate = {"box":[120,220,260,350]}
        self.assertTrue(on_same_post([259,260,268,266], [259,282,265,287], gate))
        self.assertFalse(on_same_post([120,262,132,269], [259,282,265,287], gate))

    def test_distant_jamb_of_oblique_gate_can_be_higher_than_near_jamb(self):
        data = {"opening": [160, 350, 620, 760], "threshold": None,
                "leftFoot": [170, 630], "rightFoot": None}
        gate = opening_reference(data, {"heading": 90, "pitch": -8, "fov": 64}, "scene", [388, 280, 404, 292])
        self.assertEqual(set(gate["feet"]), {"left"})
        self.assertFalse(gate["nearMeasured"])

    def test_common_visible_ground_contact_calibrates_occluded_end_of_same_threshold(self):
        road = MultiLineString([[(0, 0), (50, 0)]])
        ends = {"left": Point(12, 6), "right": Point(16, 6)}
        marker = Point(16.3, 6)
        views = []
        for x, visible in ((9, ("left", "right")), (18, ("left",))):
            camera = Point(x, 0)
            pose = make_pose({"pano": str(x)}, azimuth(camera, Point(14, 6)), -10, 80)
            feet = {name: azimuth(camera, ends[name]) for name in visible}
            pixels = {name: ray_pixel(pose, yaw, math.degrees(math.atan2(-2.6, camera.distance(ends[name]))))
                      for name, yaw in feet.items()}
            views.append({"point": camera, "digest": str(x), "pano": str(x),
                          "gateRef": {"pose": pose, "feet": feet, "footPixels": pixels, "nearMeasured": False}})
        measured = common_threshold(*views, marker, road, [])
        self.assertLess(measured.distance(ends["right"]), .01)
        views[1]["gateRef"]["feet"] = {}
        self.assertIsNone(common_threshold(*views, marker, road, []))

    def test_resume_centers_the_same_camera_once_and_preserves_the_other_house(self):
        pose = {"pano": "p", "heading": 140, "pitch": -4, "fov": 10}
        latest = {"order": 3, "mode": "alternate_detail", "pose": pose, "targetId": "pending",
                  "read": {"state": "inspected", "plaque": [180, 165, 239, 201], "marks": [], "digest": "close"}}
        work = {"shots": {"a": latest}}
        paired = {"status": "paired", "candidateId": "saved"}
        result = {"doors": [paired, {"status": "read", "reading": {"digest": "close"}}]}
        corrected = centered_detail(latest)
        self.assertEqual(corrected["pano"], pose["pano"])
        self.assertLess(corrected["fov"], pose["fov"])
        self.assertNotEqual(corrected["heading"], pose["heading"])
        self.assertTrue(remaining_refocus(work, result, {"pending"}))
        self.assertEqual(work["completedDoors"], [paired])
        self.assertFalse(remaining_refocus(work, result, {"pending"}))
        self.assertFalse(remaining_refocus({"shots": {"a": latest, "b": {
            **latest, "order": 4, "mode": "alternate_centered"}}}, result, {"pending"}))

    def test_a_plate_without_entrance_context_keeps_the_photo_and_no_guessed_owner(self):
        pose = {"pano": "one", "heading": 180, "pitch": 0, "fov": 48,
                "point": {"lng": 12, "lat": 0}}
        action = {"id": 0, "pose": pose, "aim": {"lng": 10, "lat": 5}, "candidateId": "roof-fragment"}
        mark = {"literal": "18-J1", "gate": None, "angle": [180, 0]}
        reading = {"marks": [mark], "unassignedPlate": True}
        state = {"shots": {}}
        with patch("google_selection_scan.read_selection_view", return_value=(pose, reading)), \
                patch("google_selection_scan.point_on_row") as estimate:
            photograph(self.route, [0, 0, 20], None, action, None, lambda _: None, state,
                       door_ocr=True, frontages=object())
        estimate.assert_not_called()
        retained, = state["shots"][pose_id(pose)]["read"]["marks"]
        self.assertEqual(retained["literal"], "18-J1")
        self.assertNotIn("candidateId", retained)
        self.assertNotIn("displayPoint", retained)

    def test_entrance_outside_roof_must_still_have_one_frontage(self):
        spec = {"range": street_range([house("a", box(1, 5, 10, 11)), house("b", box(10, 5, 17, 11))])}
        frontages = StreetFrontages(self.route, spec, {})
        self.assertEqual(frontages.owner(Point(5, 2.5)), "a")
        self.assertEqual(frontages.owner(Point(13, 3)), "b")
        self.assertIsNone(frontages.owner(Point(10, 3)))
        self.assertIsNone(frontages.owner(Point(5, -2.5)))

    def test_a_duplicate_number_cannot_verify_two_different_houses(self):
        spec = {"range": street_range([house("a", box(1, 5, 10, 11)), house("b", box(10, 5, 17, 11))])}
        shared = {"status": "paired", "number": "16", "literal": "16-J1"}
        rows, unassigned, _ = house_rows(spec, {}, [{"doors": [{**shared, "candidateId": "a"},
                                                            {**shared, "candidateId": "b"}]}])
        self.assertEqual([row["status"] for row in rows], ["conflict", "conflict"])
        self.assertEqual(unassigned, ["16"])

    def test_a_street_search_reuses_its_job_and_tracks_its_own_requests(self):
        with TemporaryDirectory() as directory, patch("survey_ledger.LIMIT", 1):
            store = Ledger(Path(directory) / "jobs.sqlite3", Path(directory) / "addresses.sqlite3")
            campaign = store.submit({"kind": "area"})
            spec = {"kind": "frontage", "street": self.route.street, "postcode": "70200", "revision": "v"}
            job = store.submit({**spec, "range": {"snapshot": True}})
            self.assertEqual(store.submit({**spec, "range": {"snapshot": False}}), job)
            with store.write() as db:
                store.charge(db, campaign, "vision")
                store.charge(db, job, "vision")
                with self.assertRaisesRegex(SurveyPause, "openai_budget"):
                    store.charge(db, job, "vision")
            self.assertEqual(store.stats(job)[0], {"vision": 1})

    def test_an_alternate_that_reads_a_plate_updates_the_next_camera_aim(self):
        cameras = [{"pano": str(i), "heading": 0, "pitch": 0, "fov": 48,
                    "point": {"lng": i, "lat": 0}} for i in range(3)]
        aim = {"lng": 3, "lat": 5}
        target = {"id": 1, "candidateId": "house", "aim": aim, "pose": cameras[0]}
        state = {"stops": {}, "shots": {pose_id(cameras[0]): {**target, "mode": "first", "read": {
            "marks": [], "door": [1, 1, 60, 60], "state": "inspected"}}}}
        choices = []

        def alternate(route, location, source, stops, used, clue, **options):
            choices.append((source["pano"], location.x))
            return next((pose for pose in cameras if pose["pano"] not in used), None)

        def photograph(route, span, local, action, client, reserve, state, **options):
            mark = {"number": "18", "candidateId": "house", "displayPoint": {"lng": 5, "lat": 5}}
            state["shots"][pose_id(action["pose"])] = {**action, "read": {"marks": [mark]}}

        def run_choices(steps, *args, **kwargs):
            for _ in steps:
                pass

        with patch("google_selection_scan.drive_scan", side_effect=run_choices), \
                patch("google_selection_scan.alternate_view", side_effect=alternate), \
                patch("google_selection_scan.photograph", side_effect=photograph), \
                patch("google_selection_scan.evaluate", return_value=([], [])), \
                patch.object(self.route, "coordinate", create=True, side_effect=lambda p: {"lng": p.x, "lat": p.y}):
            refine_frontage(self.route, None, None, target, state, None, None, lambda: None, object(), {})
        self.assertIn(("0", 3), choices)
        self.assertIn(("1", 5), choices)
