import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agents.tool_context import ToolContext

from facade_scan_agent import drive_scan


class FacadeAgentTests(unittest.TestCase):
    def test_agent_can_choose_next_view_after_reading_and_falls_back_to_finish(self):
        choices = []

        def scan():
            choices.append((yield {"views": [{"view": 1, "canEnlarge": False}]}))
            choices.append((yield {"lastView": {"readings": ["18-J1"]},
                                   "views": [{"view": 3, "canEnlarge": True}]}))
            choices.append((yield {"lastView": {"readings": ["16-J1"]},
                                   "views": [{"view": 2, "canEnlarge": False}]}))
            return {"status": "matched"}

        async def agent_run(agent, summary, **kwargs):
            tool = agent.tools[0]
            context = ToolContext(context=None, tool_name=tool.name, tool_call_id="fixture", tool_arguments="{}")
            first = await tool.on_invoke_tool(context, json.dumps({"view": 1, "enlarge": True}))
            self.assertEqual(first["lastView"]["readings"], ["18-J1"])
            stale = await tool.on_invoke_tool(context, json.dumps({"view": 1, "enlarge": False}))
            self.assertEqual(stale["status"], "invalid_view")
            second = await tool.on_invoke_tool(context, json.dumps({"view": 3, "enlarge": True}))
            self.assertEqual(second["lastView"]["readings"], ["16-J1"])
            return SimpleNamespace(context_wrapper=SimpleNamespace(usage=SimpleNamespace(
                requests=3, input_tokens=52, output_tokens=27,
            )))

        report = Mock()
        with patch("agents.Runner.run", side_effect=agent_run):
            self.assertEqual(drive_scan(scan(), "14", float("inf"), "fixture", report), {"status": "matched"})
        self.assertEqual(choices, [(1, False), (3, True), None])
        report.assert_called_once_with({"requests": 3, "inputTokens": 52, "outputTokens": 27})
