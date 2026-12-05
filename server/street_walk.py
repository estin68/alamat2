"""Drive the browser's street tools from a bounded investigation job."""

import asyncio
import json
import logging
import os
import re
from math import isfinite
from time import monotonic
from house_number_vision import on_model_http_request

LOG = logging.getLogger(__name__)
FRAME_LIMIT = 28
NUMBER = re.compile(r"[0-9]{1,8}[A-Z]?")
LITERAL = re.compile(r"[0-9A-Za-z /\-]{1,24}")
FAILURES = {"unavailable", "frame_failed"}


def valid_station(value):
    return type(value) in (int, float) and isfinite(value) and 0 <= value <= 200_000


def options_from(entries):
    if not isinstance(entries, list) or len(entries) > 80:
        return {}
    return {entry["view"]: {key: entry[key] for key in ("view", "side", "station")} for entry in entries if isinstance(entry, dict)
            and type(entry.get("view")) is int and 0 < entry["view"] <= 80
            and type(entry.get("side")) is int and entry["side"] in (-1, 1)
            and valid_station(entry.get("station"))}


def checked_read(value):
    if not isinstance(value, dict) or value.get("status") != "read":
        return None
    number, literal, pano = (value.get(field) for field in ("number", "literal", "pano"))
    if (not isinstance(number, str) or not NUMBER.fullmatch(number) or not isinstance(literal, str)
            or not LITERAL.fullmatch(literal) or not isinstance(pano, str) or not 1 <= len(pano) <= 160
            or not valid_station(value.get("station")) or type(value.get("side")) is not int
            or value["side"] not in (-1, 1)):
        return None
    return {"number": number, "literal": literal, "station": value["station"], "side": value["side"], "pano": pano}


def recommended_view(options, reads, target, origin):
    """A single number has no direction. Agreeing same-side reads can steer a walk."""
    exact = next((item for item in reads if item["number"] == target), None)
    if exact:
        return min(options, key=lambda item: (item["side"] != exact["side"], abs(item["station"] - exact["station"])))
    if not target or not target.isdigit():
        return min(options, key=lambda item: abs(item["station"] - origin))
    wanted = int(target)
    runs = []
    for side in (-1, 1):
        anchors = sorted((int(item["number"]), item["station"]) for item in reads
                         if item["side"] == side and item["number"].isdigit() and int(item["number"]) % 2 == wanted % 2)
        by_number = {}
        for value, station in anchors:
            by_number.setdefault(value, []).append(station)
        if any(max(stations) - min(stations) > 6 for stations in by_number.values()):
            continue
        stations = [(value, sum(points) / len(points)) for value, points in by_number.items()]
        if len(stations) < 2:
            continue
        grades = [(end - start) / (higher - lower) for (lower, start), (higher, end) in zip(stations, stations[1:])]
        if any(not 1.5 <= abs(grade) <= 9 or grade * grades[0] <= 0 for grade in grades):
            continue
        before = next((item for item in reversed(stations) if item[0] < wanted), None)
        after = next((item for item in stations if item[0] > wanted), None)
        if before and after:
            estimate = before[1] + (after[1] - before[1]) * (wanted - before[0]) / (after[0] - before[0])
        else:
            nearest = before or after
            grade = grades[-1] if before else grades[0]
            step = max(-2, min(2, wanted - nearest[0]))
            estimate = nearest[1] + grade * step
        runs.append((side, estimate))
    if len(runs) == 1:
        side, station = runs[0]
        return min(options, key=lambda item: (item["side"] != side, abs(item["station"] - station)))
    agreeing_side = {item["side"] for item in reads if item["number"].isdigit() and int(item["number"]) % 2 == wanted % 2}
    if len(agreeing_side) == 1:
        side = agreeing_side.pop()
        nearest = min((item for item in reads if item["side"] == side and item["number"].isdigit()
                       and int(item["number"]) % 2 == wanted % 2), key=lambda item: abs(int(item["number"]) - wanted))
        return min(options, key=lambda item: (item["side"] != side, abs(item["station"] - nearest["station"])))
    return min(options, key=lambda item: abs(item["station"] - origin))


def walk_street(context, exchange, progress, cancelled, *, key, report_usage):
    deadline = monotonic() + 64
    initial = exchange({"kind": "start", **context}, deadline)
    options = options_from(initial.get("options"))
    origin = initial.get("origin")
    if not options or not valid_station(origin):
        return {"views": [], "stopReason": initial.get("status", "no_coverage")}

    target = context["number"]
    checked, reads, attempts = [], [], set()
    supplied_neighbors = initial.get("knownNeighbors")
    known = [read for entry in supplied_neighbors[:16] if (read := checked_read(entry))] if isinstance(supplied_neighbors, list) else []
    last = None
    stop = None
    failures = 0
    bracket = None
    bracket_checked_at = -1
    pair_checked_at = 0

    def remaining():
        return [option for index, option in options.items() if (index, False) not in attempts]

    def allowed_views(pending):
        # Once a physical reading supports a side, spend the search budget on that row.
        parity = int(target) % 2 if target and target.isdigit() else None
        sides = {item["side"] for item in reads if item["number"].isdigit() and int(item["number"]) % 2 == parity}
        return [option for option in pending if option["side"] in sides] if len(sides) == 1 else pending

    def state():
        pending = allowed_views(remaining())
        suggested = recommended_view(pending, [*known, *reads], target, origin) if pending else None
        nearby = sorted(pending, key=lambda option: abs(option["station"] - (suggested or {"station": origin})["station"]))
        return {"target": target, "recommendedView": suggested["view"] if suggested else None, "available": nearby[:10],
                "last": last, "observed": [{k: v for k, v in read.items() if k != "pano"} for read in reads],
                "verifiedNeighbors": [{k: v for k, v in read.items() if k != "pano"} for read in known],
                "canEnlarge": last is not None and (last["view"], True) not in attempts and last["status"] in ("read", "unreadable", "ambiguous"),
                "stopReason": stop}

    def inspect(view, enlarge):
        nonlocal last, stop, failures
        if stop or cancelled.is_set() or monotonic() >= deadline or len(attempts) >= FRAME_LIMIT:
            return {"status": "finished"}
        if view not in options or (view, enlarge) in attempts or (enlarge and (view, False) not in attempts):
            return {"status": "invalid_view"}
        if not enlarge and not any(item["view"] == view for item in allowed_views(remaining())):
            return {"status": "stay_on_observed_side", **state()}
        attempts.add((view, enlarge))
        reply = exchange({"kind": "inspect", "view": view, "enlarge": enlarge}, deadline)
        observed = checked_read(reply)
        status = reply.get("status")
        if status not in ("read", "unreadable", "ambiguous", "duplicate", "no_coverage", "unavailable", "frame_failed", "timeout", "cancelled"):
            status = "unreadable"
        if status == "read" and not observed:
            status = "unreadable"
        last = {"view": view, "enlarged": enlarge, "status": status, "readings": [observed["literal"]] if observed else []}
        checked.append(last)
        if observed:
            reads.append({**observed, "view": view, "enlarged": enlarge})
        progress(last)
        failures = failures + 1 if status in FAILURES else 0
        if failures >= 3 or status in ("cancelled", "timeout"):
            stop = status
        return state()

    def check_bracket():
        nonlocal bracket, bracket_checked_at
        if not target or not target.isdigit() or len({item["number"] for item in [*known, *reads]}) < 2:
            return {"status": "needs_neighbors"}
        if bracket_checked_at != len(reads):
            result = exchange({"kind": "bracket", "number": target}, deadline)
            bracket = result.get("status") if result.get("status") in ("unique", "needs_neighbors") else "ambiguous"
            bracket_checked_at = len(reads)
        return {"status": bracket}

    if key and report_usage:
        totals = {"requests": 0, "inputTokens": 0, "outputTokens": 0}
        failed = False
        try:
            from agents import Agent, ModelSettings, OpenAIResponsesModel, RunConfig, RunHooks, Runner, function_tool
            from agents.exceptions import MaxTurnsExceeded
            from openai import AsyncOpenAI, DefaultAsyncHttpxClient

            class WalkUsage(RunHooks):
                async def on_llm_end(self, context, agent, response):
                    totals["requests"] += response.usage.requests
                    totals["inputTokens"] += response.usage.input_tokens
                    totals["outputTokens"] += response.usage.output_tokens

            @function_tool
            async def inspect_view(view: int, enlarge: bool) -> dict:
                """Read a listed view, or enlarge the last inspected view once."""
                return await asyncio.to_thread(inspect, view, enlarge)

            @function_tool
            def observed_neighbors() -> dict:
                """List actual blind readings with their road stations and sides; see the geometry-based next view."""
                return state()

            @function_tool
            async def check_between_neighbors() -> dict:
                """Check whether the target has one independently supported building between observed neighbors."""
                return await asyncio.to_thread(check_bracket)

            async def run():
                transport = DefaultAsyncHttpxClient(event_hooks={"request": [on_model_http_request]})
                async with AsyncOpenAI(api_key=key, timeout=6, max_retries=0, http_client=transport) as client:
                    agent = Agent(name="Alamat street walk", model=OpenAIResponsesModel(
                        model=os.environ.get("ALAMAT_AGENT_MODEL", "gpt-5.4-mini"), openai_client=client),
                        tools=[inspect_view, observed_neighbors, check_between_neighbors],
                        model_settings=ModelSettings(parallel_tool_calls=False, store=False),
                        instructions="Take the recommended first view. Use inspect_view repeatedly. With one number check both directions. "
                        "Use only observed same-side numbers and stations to choose the next view. When numbers decrease away from "
                        "the target, try the other direction. Enlarge an unreadable view when useful. After a match check from another "
                        "station. When a number is occluded, look for neighbors on both sides and use check_between_neighbors. "
                        "The application decides verification.")
                    try:
                        await asyncio.wait_for(Runner.run(agent, json.dumps(state()), max_turns=9, hooks=WalkUsage(),
                            run_config=RunConfig(tracing_disabled=True)), timeout=max(0, deadline - monotonic()))
                    except (MaxTurnsExceeded, TimeoutError):
                        pass

            asyncio.run(run())
        except Exception as error:
            LOG.info("Street walk agent unavailable: %s", type(error).__name__)
            failed = True
        if totals["requests"]:
            report_usage(totals)
        if failed:
            report_usage(None)

    while not stop and not cancelled.is_set() and monotonic() < deadline and len(attempts) < FRAME_LIMIT:
        found = [entry for entry in reads if entry["number"] == target]
        if len(found) > pair_checked_at and len({entry["pano"] for entry in found}) >= 2:
            pair_checked_at = len(found)
            if exchange({"kind": "verify", "number": target}, deadline).get("status") == "corroborated":
                break
        narrowed = last and not last["enlarged"] and (last["view"], True) not in attempts and (
            last["status"] == "ambiguous" or (last["status"] == "unreadable" and target and reads)
            or any(entry["view"] == last["view"] for entry in found))
        if narrowed:
            inspect(last["view"], True)
        else:
            pending = allowed_views(remaining())
            if not pending:
                break
            inspect(recommended_view(pending, [*known, *reads], target, origin)["view"], False)
    return {"views": checked, "stopReason": stop or ("cancelled" if cancelled.is_set() else
            "budget" if monotonic() >= deadline or len(attempts) >= FRAME_LIMIT else "complete")}
