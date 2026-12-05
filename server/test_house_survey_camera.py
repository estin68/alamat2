import unittest
import asyncio
import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image
from agents.tool_context import ToolContext
from shapely.geometry import shape

from house_survey_camera import CameraView, SelectedView, camera_agent, reframe, run_camera_session
from house_survey_camera_actions import check_camera_action
from house_survey_fixture import coords, outline, point, preview
from house_survey_geometry import SurveyGeometry
from house_survey_gate_resolution import registered_gatepost


def stop(name, x, y):
    return {"pano": name, "point": coords(x, y)}


class SurveyCameraTest(unittest.TestCase):
    def setUp(self):
        self.geometry = SurveyGeometry(shape(preview()["selection"]))
        self.house = outline(1, 0)

    def test_zoomed_plaque_at_rounded_post_edge_is_eligible_for_a_blind_check(self):
        wide = {"pano": "front", "heading": 0, "pitch": -3, "fov": 100}
        detail = {"pano": "front", "heading": 19.4, "pitch": -7, "fov": 10}
        home = {"gateBoundary": {"run": "reference", "cue": "pale gate", "views": [{
            "pose": wide, "sha256": "digest", "leftPost": [665, 629], "rightPost": [879, 625]}]}}
        region = [413, 489, 507, 529]
        registered = registered_gatepost(home, detail, region)
        self.assertIsNotNone(registered)
        self.assertAlmostEqual((registered.marker[0] + registered.marker[2]) / 2, 643.5953, places=3)
        self.assertIsNone(registered_gatepost(home, detail, [382, 489, 476, 529]))
        self.assertIsNone(registered_gatepost(home, {**detail, "pano": "neighbor"}, region))

    def test_door_aligned_camera_beats_frontage_midpoint(self):
        home = {**self.house, "facade": [point(2, 7.5), point(4, 7.5)]}
        frontal, oblique = stop("door-front", 3, -2), stop("frontage-middle", 0, -1.8)
        allowed, rejected = self.geometry.camera_search(home, [oblique, frontal], [])
        self.assertEqual(allowed, [frontal, oblique])
        self.assertEqual(rejected, [])
        pose = self.geometry.shot(home, allowed[0], "door")
        self.assertEqual(pose["viewAngle"], "frontal")
        self.assertAlmostEqual(pose["heading"], 0, places=1)
        self.assertEqual(self.geometry.shot(home, oblique, "door")["viewAngle"], "oblique")
        self.assertLess(self.geometry.local_point(pose["aim"]).distance(self.geometry.local_point(coords(3, 7.5))), 0.01)
        self.assertLess(self.geometry.local_point(self.geometry.stations(home)[0]).distance(
            self.geometry.local_point(coords(3, 0))), 0.01)

    def test_gate_fallback_favors_a_small_retreat_within_the_same_frontage(self):
        near, farther, neighbor = stop("near", 0, -.65), stop("retreat", 0, -3.65), stop("neighbor", 7, -3)
        first = self.geometry.shot(self.house, near, "door")
        self.assertEqual(self.geometry.gate_cameras(self.house, [near, neighbor, farther], [], first), [farther, near])
        self.assertEqual(self.geometry.gate_cameras(self.house, [near], [], first), [near])
        gate = self.geometry.shot(self.house, farther, "gate")
        self.assertGreater(gate["fov"], first["fov"])
        self.assertAlmostEqual(gate["aim"]["lat"], coords(0, 6)["lat"], places=7)

    def test_frontal_search_samples_the_facade_axis_on_a_skewed_road(self):
        home = {**self.house, "facade": [point(-4, 15), point(4, 17)]}
        center_sample = self.geometry.stations(home)[0]
        self.assertLess(self.geometry.local_point(center_sample).distance(self.geometry.local_point(coords(4, 0))), 0.01)

    def test_door_uses_nearby_oblique_station_when_no_station_is_in_front(self):
        oblique, too_far = stop("door-oblique", 6, -1.8), stop("next-plot", 10, -1.8)
        allowed, rejected = self.geometry.camera_search(self.house, [oblique, too_far], [])
        self.assertEqual(allowed, [oblique])
        self.assertEqual(rejected, [{**too_far, "reason": "outside_frontage"}])
        self.assertEqual(self.geometry.shot(self.house, oblique, "door")["viewAngle"], "oblique")
        blocker = self.geometry.polygon(outline(2, 8.9))
        shifted_door = {**self.house, "facade": [point(3.6, 16), point(4.6, 16)]}
        self.assertEqual(self.geometry.cameras(shifted_door, [oblique], [blocker]), [])

    def test_unknown_facade_does_not_become_a_roof_aim(self):
        home = {**self.house, "facade": None}
        road = stop("near", 0, -1)
        self.assertEqual(self.geometry.stations(home), [])
        self.assertEqual(self.geometry.camera_search(home, [road], []), ([], [{**road, "reason": "missing_facade"}]))
        self.assertEqual(self.geometry.camera_search(home, [road], [], role="gate"), ([road], []))
        with self.assertRaisesRegex(ValueError, "front door"):
            self.geometry.shot(home, road, "door")

    def test_agents_sdk_tool_drives_the_actual_fov_and_aim(self):
        pose = {**stop("one-pano", 0, -1), "heading": 90, "pitch": -3, "fov": 65}
        with Image.new("RGB", (640, 640), "white") as picture, BytesIO() as file:
            picture.save(file, "PNG")
            frame = "png", file.getvalue()
        provider = Mock(vision_model="gpt-6.2-sol", vision_key="test", camera_event_sink=None)
        provider.frame.return_value = frame
        view = CameraView(pose, frame, "Target gate")

        async def choose(agent, _messages, **_settings):
            tool = agent.tools[0]
            context = ToolContext(context=None, tool_name=tool.name, tool_call_id="capture", tool_arguments="{}")
            bad = await tool.on_invoke_tool(context, json.dumps({"view": 9, "pixels": [340, 330, 410, 380], "field_of_view": 24}))
            self.assertIn("current household", bad)
            provider.frame.assert_not_called()
            result = await tool.on_invoke_tool(context, json.dumps({"view": 1, "pixels": [340, 330, 410, 380], "field_of_view": 24}))
            self.assertEqual(result[1].type, "image")
            return SimpleNamespace(final_output=SelectedView(view=2))

        with patch("agents.Runner.run", side_effect=choose):
            selected = camera_agent(provider, [view], "gate", lambda _, box: box[0] > 400)
        self.assertEqual(selected.pose["pano"], pose["pano"])
        self.assertEqual(selected.pose["fov"], 24)
        self.assertNotEqual(selected.pose["heading"], pose["heading"])
        self.assertTrue(selected.directed)
        provider.frame.assert_called_once_with(selected.pose)

    def test_native_stream_pairs_only_camera_calls_and_does_not_persist_images_or_readings(self):
        event_log = []
        provider = SimpleNamespace(vision_model="gpt-6.2-sol", camera_event_sink=lambda *event: event_log.append(event))
        raw = SimpleNamespace(name="check_view_and_direct_camera", call_id="call-a", arguments=json.dumps(
            {"observation": {"number": "neighbor"}, "next_view": {"kind": "native", "fov": 24}}))

        async def events():
            yield SimpleNamespace(type="raw_response_event")
            for name, item in [("tool_called", raw), ("tool_output", {"call_id": "another", "output": "pixels"}),
                               ("tool_output", {"call_id": "call-a", "output": "pixels"})]:
                yield SimpleNamespace(type="run_item_stream_event", name=name, item=SimpleNamespace(raw_item=item))

        session = SimpleNamespace(stream_events=events, is_complete=True, final_output="done")
        runner = Mock()
        runner.run_streamed.return_value = session
        self.assertIs(asyncio.run(run_camera_session(provider, runner, "agent", [])), session)
        detail = {"model": "gpt-6.2-sol", "tool": "check_view_and_direct_camera", "action": "native", "fov": 24}
        self.assertEqual(event_log, [("call-a", "tool_called", detail), ("call-a", "tool_output", detail)])

    def test_camera_returns_first_fov_that_fits_and_reuses_existing_image(self):
        pose = {**stop("test", 0, -1), "heading": 180, "pitch": 0, "fov": 70}
        request = {"kind": "native", "region": [100, 200, 900, 700], "fov": 10}
        feedback = check_camera_action(request, pose, [], [])
        self.assertEqual(feedback["reason"], "outside_frame")
        allowed_fov = feedback["minimumFov"]
        self.assertGreater(allowed_fov, 10)
        self.assertIsNone(reframe(pose, request["region"], allowed_fov - 1))
        revision = {**request, "fov": allowed_fov}
        accepted = check_camera_action(revision, pose, [], [])
        self.assertEqual((accepted["status"], accepted["pose"]["fov"]), ("ready", allowed_fov))
        reuse = check_camera_action(revision, pose, [], [(2, accepted["pose"], "native")])
        self.assertEqual(reuse, {"status": "reused", "reason": "same_view", "existingAttempt": 2})

    def test_camera_never_reframes_a_neighbors_plaque_or_substitutes_another_station(self):
        pose = {**stop("test", 0, -1), "heading": 180, "pitch": 0, "fov": 70}
        request = {"kind": "native", "region": [100, 200, 900, 700], "fov": 10}
        self.assertEqual(check_camera_action(request, pose, [], [], can_aim=lambda _: False)["reason"], "outside_house")
        self.assertEqual(check_camera_action({"kind": "move", "station": 2}, pose, [pose], [])["reason"],
                         "unknown_station")

    def test_camera_rejects_a_zoom_that_would_cut_off_the_target(self):
        pose = {**stop("test", 0, -1), "heading": 180, "pitch": 0, "fov": 70}
        self.assertIsNone(reframe(pose, [100, 200, 900, 700], 10))
