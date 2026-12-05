import unittest
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from shapely.geometry import LineString, shape

from house_survey_census import Segment
from house_survey_fixture import coords, point, rectangle
from house_survey_geometry import SurveyGeometry
from house_survey_roofs import Roof, compose_plan, pairings, reconcile_reflected_gates, roof_witnesses
from house_survey_store import SurveyStore


class RoofCensusTest(unittest.TestCase):
    def setUp(self):
        self.area = rectangle(0, 3, 24, 29)
        self.geo = SurveyGeometry(shape(self.area))
        self.road = [point(-15, 0), point(40, 0)]
        road = self.geo.local(LineString(self.road))
        self.roofs = [Roof(str(x), self.geo.local(shape(rectangle(x, 5, x+6, 25))), road, "Jalan A")
                      for x in (0, 6, 12)]
        self.scope = self.geo.local(shape(self.area))
        self.segment = Segment(self.geo, self.scope, road, [], (1, 0), (0, 1), *self.extent(),
                               self.scope.bounds[0], self.scope.bounds[2], True)

    def extent(self):
        west, south, east, north = self.scope.bounds
        return west, east, south, north

    def home(self, key, x):
        view = {"sha256": sha256(key.encode()).hexdigest(), "leftPost": [200, 600], "rightPost": [640, 610]}
        return {"id": key, "geometry": rectangle(x-3, 5, x+3, 13), "anchor": coords(x, 9), "road": self.road,
                "frontage": [point(x-2, 6), point(x+2, 6)], "gateBoundary": {
                    "views": [view], "point": coords(x, 6), "mapPoint": coords(x, 6), "status": "partial",
                    "uncertainEdges": []}}

    def test_full_roof_survives_half_depth_camera_window(self):
        a, b = self.home("first", 3), self.home("second", 9)
        gaps = [{"issue": "uncertain_outline", "geometry": rectangle(18, 5, 24, y)} for y in (16,22)]
        homes, remaining, _ = compose_plan(self.geo, coords(1, 5), ([a, b], gaps, []), self.roofs,
                                           [("0", a, {"gateCue": "独立车道"})])
        matched, gate_only = homes
        self.assertLess(self.geo.local(shape(matched["mapGeometry"])).symmetric_difference(self.roofs[0].polygon).area, .01)
        self.assertEqual(matched["gateBoundary"]["pairingViews"], a["gateBoundary"]["views"])
        self.assertIsNone(gate_only["mapGeometry"])
        self.assertEqual(gate_only["anchor"], b["gateBoundary"]["point"])
        self.assertEqual([g["issue"] for g in remaining].count("roof_candidate"), 2)
        self.assertEqual([g["issue"] for g in remaining].count("uncertain_outline"), 1)
        for index, g in enumerate(remaining):
            self.assertTrue(all(self.geo.polygon(g).intersection(self.geo.polygon(other)).area < .01
                                for other in remaining[index+1:]))

    def test_ambiguous_gate_is_not_assigned_to_two_roofs(self):
        a, b = self.home("first", 3), self.home("second", 9)
        both = [("first-roof", a, {}), ("second-roof", a, {})]
        self.assertEqual(pairings(self.geo, [a, b], both), {})
        focused = {**a, "focused": True}
        self.assertEqual(pairings(self.geo, [a, b], both+[("second-roof", focused, {})]), {"second-roof": "first"})
        self.assertEqual(pairings(self.geo, [a,b], [("roof", a, {}), ("roof", b, {})]), {})

    def test_roof_separated_from_photographed_posts_or_facing_side_street_stays_unmatched(self):
        s = self.segment
        point_on_roof = self.roofs[2].polygon.centroid
        u, n = s.axis(point_on_roof)
        home = {"roofPoint": [1000*(u-s.left)/(s.right-s.left), 1000*(s.back-n)/(s.back-s.front)]}
        cross_road = self.geo.local(LineString([point(25, 0),point(25,55)]))
        wrong_side = Roof("corner", self.roofs[2].polygon, cross_road, "Side")
        entrance = self.geo.local_point(coords(15, 6))
        center, depth = s.axis(entrance)
        for roof, shift, expected in [(self.roofs[2],0,1),(self.roofs[2],-11,0),(wrong_side,0,0)]:
            with patch("house_survey_roofs.measured_opening",return_value=(center+shift-2,center+shift+2,depth,[])):
                self.assertEqual(len(roof_witnesses(s, {"homes":[home]}, [], [roof], focused=True)),expected)

    def test_oblique_duplicate_keeps_original_identity_only_with_visual_agreement(self):
        old, fresh = self.home("original",6),self.home("new",9)
        old["gateBoundary"]["views"][0]["leftPost"] = [5,610]
        store = Mock()
        store.frontage_photo.return_value = b"photo"
        provider = Mock()
        decision = {"match": 1, "uncertain": False, "fixedFeatures": ["金色横饰", "花格边墙"]}
        provider.inspect_reverse_frames.return_value = decision
        def call(checks):
            return reconcile_reflected_gates(store,"r","owner",provider,self.geo,[old,fresh],{"original"},{"roof":"new"},checks)
        self.assertIsNone(call({}))
        key = store.save_roof_check.call_args.args[2]
        self.assertEqual([h["id"] for h in call({key:(decision,[])})],["original"])
        self.assertEqual([h["id"] for h in call({key:({**decision,"uncertain":True},[])})],["original","new"])

    def test_upgrade_is_idempotent_keeps_original_outline_and_does_not_requeue_a_promoted_run(self):
        with TemporaryDirectory() as temp:
            store = SurveyStore(Path(temp)/"survey.db",Path(temp)/"frames")
            params = ("same-range-roofs","google",self.area,coords(1,5))
            run=store.create(*params,preview=True)
            _,owner=store.claim()
            with store.write(run,owner,running=True) as db:
                db.execute("INSERT INTO survey_census_segments VALUES (?,?,?,?)",(run,"segment","{}","{}"))
            home=self.home("kept",3)
            store.plan(run,owner,([home],[],[]))
            store.release(run,owner)
            store.create(*params,preview=True,upgrade_roofs=True)
            _,owner=store.claim()
            plan=compose_plan(self.geo,coords(1,5),([home],[],[]),self.roofs,[("0",home,{})])
            store.save_roof_plan(run,owner,plan)
            store.release(run,owner)
            self.assertEqual(store.snapshot(run)["roofSummary"]["paired"],1)
            self.assertEqual(store.snapshot(run)["houses"][0]["outlineVersion"],2)
            store.create(*params,preview=True,upgrade_roofs=True)
            self.assertEqual(store.snapshot(run)["state"],"outlined")
            store.create(*params)
            store.create(*params,preview=True,upgrade_roofs=True)
            self.assertEqual(store.snapshot(run)["phase"],"capture")
