import asyncio
import json
from io import BytesIO
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from PIL import Image
import httpx
from openai import AsyncOpenAI
from pydantic import ValidationError
from shapely.geometry import Point

from house_survey_boundary_agent import Inventory, Posts, dispatch_model_responses, inspect_segment
from house_survey_google import GoogleSurvey, SurveyError


class BoundaryAgentTest(TestCase):
    def test_structured_results_do_not_coerce_booleans_or_coordinates(self):
        with self.assertRaises(ValidationError):
            Inventory.model_validate_json('{"complete":"false","reason":"","homes":[]}')
        with self.assertRaises(ValidationError):
            Posts.model_validate_json('{"view":true,"leftPost":[100,200],"rightPost":["500",200]}')

    def test_each_response_checks_access_refreshes_lease_and_records_its_usage(self):
        events = []
        provider = SimpleNamespace(
            check_access=lambda: events.append("access"),
            dispatch=lambda kind: events.append(("dispatch", kind)),
            record_usage=lambda kind, usage: events.append(("usage", kind, usage)),
        )

        class Model:
            async def get_response(self, turn):
                events.append(("request", turn))
                return SimpleNamespace(usage=turn)

        async def respond():
            model = dispatch_model_responses(Model, provider, "frontage_agent")()
            await model.get_response(1)
            await model.get_response(2)

        asyncio.run(respond())
        self.assertEqual(events, [
            "access", ("dispatch", "frontage_agent"), ("request", 1), ("usage", "frontage_agent", 1),
            "access", ("dispatch", "frontage_agent"), ("request", 2), ("usage", "frontage_agent", 2),
        ])

    def test_pause_error_preserves_its_code_and_prevents_model_request(self):
        provider = Mock(vision_key="local-test-key", vision_model="gpt-6.test")
        provider.check_access.side_effect = SurveyError("google_paused", "paused", 409)

        async def run(agent, *_args, **_kwargs):
            await agent.model.get_response()

        with patch("agents.Runner.run", side_effect=run), self.assertRaises(SurveyError) as raised:
            self.inspect(provider)
        self.assertEqual(raised.exception.code, "google_paused")
        provider.dispatch.assert_not_called()

    def test_unstructured_model_output_raises_a_recoverable_provider_error(self):
        provider = Mock(vision_key="local-test-key", vision_model="gpt-6.test")
        with (patch("agents.Runner.run", return_value=SimpleNamespace(final_output=None)),
              self.assertRaises(SurveyError) as raised):
            self.inspect(provider)
        self.assertEqual(raised.exception.code, "vision_unavailable")

    def test_model_wall_clock_timeout_is_recoverable(self):
        provider = Mock(vision_key="local-test-key", vision_model="gpt-6.test")

        async def stalled(*_args, **_kwargs):
            await asyncio.Event().wait()

        async def run(agent, *_args, **_kwargs):
            await agent.model.get_response()

        with (patch("agents.OpenAIResponsesModel.get_response", side_effect=stalled),
              patch("agents.Runner.run", side_effect=run),
              patch("house_survey_boundary_agent.MODEL_TIMEOUT", 0.01),
              self.assertRaises(SurveyError) as raised):
            self.inspect(provider)
        self.assertEqual(raised.exception.code, "vision_unavailable")
        provider.dispatch.assert_called_once_with("frontage_agent")
        provider.record_usage.assert_not_called()

    def test_billed_terminal_response_usage_is_preserved(self):
        from agents import Usage
        from agents.exceptions import ModelBehaviorError

        provider = Mock()
        usage = Usage(requests=1, input_tokens=10, output_tokens=5)
        error = ModelBehaviorError("response.incomplete")
        error._terminal_usage = usage

        class Model:
            async def get_response(self):
                raise error

        model = dispatch_model_responses(Model, provider, "frontage_agent")()
        with self.assertRaises(ModelBehaviorError):
            asyncio.run(model.get_response())
        provider.record_usage.assert_called_once_with("frontage_agent", usage)

    def test_crop_reports_its_actual_source_box_and_enforces_the_tool_limit(self):
        from agents.tool_context import ToolContext

        provider = Mock(vision_key="local-test-key", vision_model="gpt-6.test")

        async def run(agent, *_args, **_kwargs):
            args = '{"view":1,"box":[250,250,500,500],"action":"crop","field_of_view":60}'
            tool = agent.tools[0]
            context = ToolContext(context=None, tool_name=tool.name, tool_call_id="test-crop", tool_arguments=args)
            first = await tool.on_invoke_tool(context, args)
            self.assertIn("[195, 195, 555, 555]", first[0].text)
            again = await tool.on_invoke_tool(context, args)
            self.assertIn("inspection limit", again)
            self.assertEqual(agent.model_settings.max_tokens, 7000)
            return SimpleNamespace(final_output=Inventory(complete=True, homes=[], reason=""))

        with patch("agents.Runner.run", side_effect=run):
            self.assertTrue(self.inspect(provider, focus=((200, 500),))["complete"])
        provider.frontage_frame.assert_not_called()

    def test_sdk_charges_each_request_once_and_limits_duplicate_tool_calls(self):
        provider = Mock(vision_key="local-test-key", vision_model="gpt-6.test")
        google = GoogleSurvey.__new__(GoogleSurvey)
        google.vision_model = provider.vision_model
        google.usage_sink = Mock()
        provider.record_usage.side_effect = google.record_usage
        attempts = []

        def respond(request):
            payload = json.loads(request.content)
            attempts.append(payload)
            self.assertEqual(payload["max_output_tokens"], 7000)
            if len(attempts) == 1:
                self.assertFalse(payload["parallel_tool_calls"])
                arguments = json.dumps({"view": 1, "box": [250, 250, 500, 500],
                                        "action": "crop", "field_of_view": 60})
                output = [{"type": "function_call", "call_id": f"call_{index}", "name": "inspect_gate",
                           "arguments": arguments} for index in range(2)]
            else:
                tool_outputs = [entry for entry in payload["input"] if entry.get("type") == "function_call_output"]
                self.assertEqual(len(tool_outputs), 2)
                self.assertIn("inspection limit", json.dumps(tool_outputs))
                self.assertEqual(sum(json.dumps(x).count("input_image") for x in tool_outputs), 1)
                output = [{"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
                           "content": [{"type": "output_text", "annotations": [],
                                        "text": '{"complete":true,"homes":[],"reason":"checked"}'}]}]
            return httpx.Response(200, json={
                "id": f"resp_{len(attempts)}", "object": "response", "created_at": 0,
                "model": "gpt-6.test", "status": "completed", "output": output,
                "parallel_tool_calls": False, "tool_choice": "auto", "tools": [],
                "usage": {"input_tokens": 10 * len(attempts), "input_tokens_details": {"cached_tokens": 3},
                          "output_tokens": 5 * len(attempts), "output_tokens_details": {"reasoning_tokens": 0},
                          "total_tokens": 15 * len(attempts)},
            })

        def make_client(**kwargs):
            transport = httpx.MockTransport(respond)
            return AsyncOpenAI(**kwargs, http_client=httpx.AsyncClient(transport=transport))

        with patch("openai.AsyncOpenAI", side_effect=make_client):
            result = self.inspect(provider, focus=((200, 500),))
        self.assertTrue(result["complete"])
        self.assertEqual(len(attempts), 2)
        self.assertEqual(provider.dispatch.call_count, 2)
        self.assertEqual([call.args for call in google.usage_sink.call_args_list], [
            ("frontage_recheck", "gpt-6.test", {"requests": 1, "inputTokens": 10, "cachedInputTokens": 3, "outputTokens": 5}),
            ("frontage_recheck", "gpt-6.test", {"requests": 1, "inputTokens": 20, "cachedInputTokens": 3, "outputTokens": 10}),
        ])

    @staticmethod
    def inspect(provider, **kwargs):
        row = Mock(left=0, right=30)
        row.geo.local_point.return_value = Point(5, 0)
        row.axis.return_value = (5, 0)
        with Image.new("RGB", (640, 640)) as image, BytesIO() as data:
            image.save(data, "PNG")
            raw = data.getvalue()
        view = {"pose": {"point": {}, "fov": 75}, "raw": raw}
        with Image.new("RGB", (1000, 380)) as overhead:
            return inspect_segment(provider, row, [view], overhead, **kwargs)
