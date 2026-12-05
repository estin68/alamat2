"""Let an investigation select several read-only steps from the local scan."""
import asyncio
import json
import logging
import os
from time import monotonic
from house_number_vision import before_model_dispatch

LOG = logging.getLogger(__name__)
MAX_AGENT_STEPS = 4


def drive_scan(steps, number, deadline, key, report_agent, *, before_request=None):
    try:
        state = next(steps)
    except StopIteration as finished:
        return finished.value

    result = None
    done = False
    attempted = 0
    dispatched = 0
    step_error = None

    def advance(choice):
        nonlocal state, result, done, step_error
        try:
            state = steps.send(choice)
        except StopIteration as finished:
            result, state, done = finished.value, {}, True
        except Exception as exc:
            step_error = exc
            raise

    if key and report_agent and state["views"]:
        try:
            from agents import Agent, ModelSettings, OpenAIResponsesModel, RunConfig, Runner, function_tool
            from openai import AsyncOpenAI, DefaultAsyncHttpxClient

            @function_tool
            async def inspect_view(view: int, enlarge: bool) -> dict:
                """Read one listed view, or enlarge the previously read view when a repeat is offered."""
                nonlocal attempted
                if done or attempted >= MAX_AGENT_STEPS or monotonic() >= deadline:
                    return {"status": "finished"}
                option = next((item for item in state["views"] if item["view"] == view), None)
                attempted += 1
                if option is None or (option.get("repeat") and not enlarge):
                    return {"status": "invalid_view", **state}
                advance((view, enlarge and option["canEnlarge"]))
                if done or attempted >= MAX_AGENT_STEPS:
                    return {"status": "finished"}
                return state

            async def run():
                async def count_request(request):
                    nonlocal dispatched, step_error
                    try:
                        (before_request or before_model_dispatch)()
                    except Exception as exc:
                        step_error = exc
                        raise
                    dispatched += 1

                transport = DefaultAsyncHttpxClient(event_hooks={"request": [count_request]})
                async with AsyncOpenAI(api_key=key, timeout=5, max_retries=0, http_client=transport) as client:
                    model = OpenAIResponsesModel(
                        model=os.environ.get("ALAMAT_AGENT_MODEL", "gpt-5.4-mini"), openai_client=client,
                    )
                    agent = Agent(
                        name="Alamat frontage investigator", model=model, tools=[inspect_view],
                        model_settings=ModelSettings(parallel_tool_calls=False, store=False),
                        instructions=(
                            "Read several provided frontage views using inspect_view. Base every next choice on "
                            "the latest tool output, never on assumed house numbers. Start with the recommended view. "
                            "With one anchor check both directions if possible. Follow the recommended direction "
                            "when the geometry reports consistent neighbors. When a target is seen, seek an "
                            "independent view. Prefer canRevisitPlate when it revisits a visible marker from a new camera "
                            "and both road sides have been inspected. A repeat option enlarges the previous view once. "
                            "Do not decide verification."
                        ),
                    )
                    run = await Runner.run(agent, json.dumps({"target": number, **state}), max_turns=MAX_AGENT_STEPS + 1,
                                           run_config=RunConfig(tracing_disabled=True))
                    return run.context_wrapper.usage

            usage = asyncio.run(asyncio.wait_for(run(), timeout=max(0, deadline - monotonic())))
            if attempted or dispatched:
                report_agent({"requests": max(dispatched, usage.requests), "inputTokens": usage.input_tokens,
                              "outputTokens": usage.output_tokens})
        except Exception as error:
            if step_error is not None:
                raise step_error
            LOG.info("Frontage agent unavailable: %s", type(error).__name__)
            if dispatched:
                report_agent({"requests": dispatched, "inputTokens": 0, "outputTokens": 0})
            report_agent(None)
    if step_error is not None:
        raise step_error
    if not done:
        offered_repeat = next((view for view in state["views"] if view.get("repeat")), None)
        if offered_repeat:
            advance((offered_repeat["view"], True))
    while not done:
        advance(None)
    return result
