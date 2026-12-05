"""One investigation for typed addresses and drawn selections."""
import asyncio
import json
import logging
import os
import re
import sqlite3
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import closing
from threading import Condition, Event, Lock
from time import monotonic, time
from uuid import uuid4

from shapely.geometry import MultiLineString, Point
from shapely.ops import linemerge

from address_country import outside_malaysia
from address_photo_evidence import (
    camera_pose, reviewed_street_view, reviewed_street_views, save_uploaded_plate_view, uploaded_plate, uploaded_plate_views,
)
from address_postcodes import tokens
from address_resolver import address_text, registry_path
from alamat_codes import ClaimConflict, registry
from entrance_review import survey_area
from facade_index import describe_matched_facade, lookup_batch, project_road, scan_nearby
from frontage_references import frontage_review_rows
from investigation_policy import active_strategy
from house_number_vision import count_vision_dispatches, on_model_http_request
from map_address_photos import search_address_photos
from map_address_registry import SAME_DOOR_METERS, list_map_addresses, save_map_entrance, saved_map_entrance
from map_address_search import buildings_near_street, entrance_references, official_references, search_map_address
from short_address_search import investigate_address_scope
from street_frame import demo_vision_enabled, read_street_frame
from google_survey_capture import SurveyPause
from street_walk import walk_street
from street_survey import catalog as street_catalog, saved_photo, saved_progress
import google_survey_jobs as google_jobs
from survey_ledger import SurveyActive
from shapely.geometry import mapping

ROUTE = "/api/addresses/investigate"
LOG = logging.getLogger(__name__)
CAPACITY = 12
EXPIRES = 300
SCOPED_DOOR_METERS = 2
POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="alamat-investigation")
JOBS = {}
LOCK = Lock()
STREET_ACTION = Condition(LOCK)
SCOPED_ENTRANCES = """
CREATE TABLE IF NOT EXISTS investigated_entrances (
    postcode TEXT, locality TEXT, street TEXT, number TEXT, result TEXT NOT NULL,
    PRIMARY KEY(postcode, locality, street, number)
)
"""


def point(value):
    if not isinstance(value, dict) or set(value) != {"lng", "lat"}:
        raise ValueError("Invalid investigation point.")
    lng, lat = value["lng"], value["lat"]
    if any(type(item) not in (int, float) for item in (lng, lat)) or not (-180 <= lng <= 180 and -90 <= lat <= 90):
        raise ValueError("Invalid investigation point.")
    return Point(lng, lat)


def coordinates(value):
    return {"lng": value.x, "lat": value.y}


def same_words(text, phrase):
    words, part = tokens(text), tokens(phrase)
    return bool(part) and any(words[i:i + len(part)] == part for i in range(len(words) - len(part) + 1))


def external_scope(address, seed):
    if not isinstance(seed, dict) or seed.get("country") != "MY" or outside_malaysia(address, None):
        return None
    postcode, street, number = (seed.get(key) for key in ("postcode", "street", "houseNumber"))
    locality, city = seed.get("locality", ""), seed.get("city", "")
    if not all(isinstance(value, str) and len(value) <= 160 for value in (street, postcode, number, locality, city)):
        return None
    if not re.fullmatch(r"[0-9]{5}", postcode) or not re.fullmatch(r"[0-9]{1,8}[A-Z]?", number):
        return None
    if not same_words(address, postcode) or not same_words(address, street):
        return None
    # A street suffix is not a house number. Check the text before the street.
    prefix = tokens(address)
    street_words = tokens(street)
    offset = next(i for i in range(len(prefix)) if prefix[i:i + len(street_words)] == street_words)
    if number.lower() not in prefix[:offset]:
        return None
    if re.search(r"\btaman\s", address, re.I) and (not locality or not same_words(address, locality)):
        return None
    location = point(seed.get("point"))
    if not (99 <= location.x <= 120 and .8 <= location.y <= 7.6):
        return None
    return {"postcode": postcode, "locality": locality or city, "city": city, "street": street, "houseNumber": number, "point": coordinates(location)}


def scoped_records(path, postcode, locality, street):
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'investigated_entrances'").fetchone():
            return {}
        rows = db.execute("SELECT number, result FROM investigated_entrances WHERE postcode=? AND locality=? AND street=?",
                          (postcode, " ".join(tokens(locality)), " ".join(tokens(street))))
        return {number: json.loads(value) for number, value in rows}


def persist_match(path, coverage, street, number, result, *, pilot):
    if pilot:
        saved = save_map_entrance({"street": street, "houseNumber": number, "entrance": result["entrance"]},
                                  path, facade=result["facade"])
        return saved.get("addressId")
    locality = " ".join(tokens(coverage["locality"]))
    with registry(path, write=True) as db:
        db.execute(SCOPED_ENTRANCES)
        key = (coverage["postcode"], locality, " ".join(tokens(street)))
        for row in db.execute("SELECT number, result FROM investigated_entrances WHERE postcode=? AND locality=? AND street=?", key):
            existing = json.loads(row["result"])
            gap = point(existing["entrance"]).distance(point(result["entrance"])) * 111_320
            if row["number"] == number:
                if gap <= SCOPED_DOOR_METERS:
                    return existing["addressId"]
                raise ClaimConflict("The door conflicts with an earlier investigation.")
            if gap <= SCOPED_DOOR_METERS:
                raise ClaimConflict("This entrance has already been assigned to another number.")
        address_id = uuid4().hex
        db.execute("INSERT INTO investigated_entrances VALUES (?, ?, ?, ?, ?)",
                   (*key, number, json.dumps({**result, "addressId": address_id, "status": "verified"})))
        return address_id


def progress_phase(job, text):
    with LOCK:
        job["progress"] = text


def record_scan_view(job, view):
    with LOCK:
        job.setdefault("checkedViews", {})[view["view"]] = view


def record_agent_usage(job, usage):
    if usage is None:
        job["agentUnavailable"] = True
    else:
        job.update(engine="agents_sdk", usage=usage)


def choose_scan(job, scan, summary, active_strategy):
    outputs = []

    def run(strategy):
        if not outputs and not job["cancelled"].is_set():
            outputs.append(scan(strategy))
        if not outputs:
            return {"status": "cancelled"}
        result = outputs[0]
        return {"status": result["status"], "frames": result.get("scanned", 0), "numbersSeen": result.get("observed", [])}

    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if key and not job["cancelled"].is_set():
        try:
            from agents import Agent, OpenAIResponsesModel, RunConfig, Runner, function_tool
            from openai import AsyncOpenAI, DefaultAsyncHttpxClient

            @function_tool
            async def inspect_facades(prefer_numbering_direction: bool) -> dict:
                """Inspect permitted street-facing frames, preferring direction only with two consistent neighbors."""
                strategy = "neighbor_first" if prefer_numbering_direction and not job.get("evaluate") else active_strategy
                return await asyncio.to_thread(run, strategy)

            async def investigate():
                transport = DefaultAsyncHttpxClient(event_hooks={"request": [on_model_http_request]})
                async with AsyncOpenAI(api_key=key, timeout=12, max_retries=0, http_client=transport) as client:
                    model = OpenAIResponsesModel(
                        model=os.environ.get("ALAMAT_AGENT_MODEL", "gpt-5.4-mini"), openai_client=client)
                    agent = Agent(name="Alamat frontage investigator", model=model,
                                  instructions="Use the facade scan tool once. Choose numbering direction if "
                                               "geometrically consistent neighbors are available. Use balanced "
                                               "initial coverage otherwise. Registry and geometry decide the UI result.",
                                  tools=[inspect_facades])
                    result = await asyncio.wait_for(Runner.run(agent, json.dumps(summary), max_turns=3,
                                                               run_config=RunConfig(tracing_disabled=True)), timeout=55)
                    usage = result.context_wrapper.usage
                    return {"requests": usage.requests, "inputTokens": usage.input_tokens, "outputTokens": usage.output_tokens}

            job["usage"] = asyncio.run(investigate())
            job["engine"] = "agents_sdk"
        except Exception as error:
            LOG.warning("Agent unavailable: %s", type(error).__name__)
            job["agentUnavailable"] = True
    if not outputs:
        run(active_strategy)
    return outputs[0] if outputs else {"status": "cancelled", "scanned": 0}


def local_survey_street(street, postcode, locality):
    pilot, streets, *_ = survey_area()
    if postcode == pilot["postcode"] and tokens(locality) in pilot["names"]:
        return next((item["name"] for item in streets if tokens(street) in item["names"]), None)
    return None


def saved_views_near_selection(path, postcode, locality, street, number, area, excluded):
    # Cameras can be on the road outside the selected buildings. The frontend
    # tests the saved heading against the actual polygon before showing a clue.
    nearby = area.buffer(.00032)
    scope = (path, postcode, locality, street, number)
    entries = {}
    for entry in [*uploaded_plate_views(*scope), *reviewed_street_views(*scope)]:
        evidence = entry.get("plate") or entry["review"]
        observed = entry["number"]
        if observed not in excluded and nearby.covers(point(evidence["viewpoint"]["point"])):
            entries.setdefault(observed, entry)
    if not entries:
        return None
    _, _, roads, buildings, *_ = survey_area()
    paths = [road["coordinates"] for road in roads if road["name"] == street]
    return {"entries": [entries[number] for number in sorted(entries, key=lambda number: (len(number), number))],
            "geometry": {"paths": paths, "buildings": buildings_near_street(MultiLineString(paths), buildings)}}


def investigate(street, postcode, locality, number, area, seed, job, *, scope=None):
    path = registry_path()
    pilot_street = local_survey_street(street, postcode, locality)
    is_pilot = pilot_street is not None
    if not is_pilot and scope is None:
        return {"status": "outside_survey", "scanned": 0, "entrances": []}
    if is_pilot:
        street = pilot_street
        pilot, *_ = survey_area()

    progress_phase(job, "正在检查已核对的门口…")
    saved = scoped_records(path, postcode, locality, street)
    references = {}
    official = {}
    conflicts = set()
    prior = saved.get(number) if number else None
    attached = uploaded_plate(path, postcode, locality, street, number) if not area else None
    if is_pilot:
        official, conflicts = official_references(pilot, street)
        if number:
            prior = search_address_photos({"street": street, "postcode": postcode, "houseNumber": number})
        if not area and prior and prior["status"] == "verified":
            return prior
        references = {ref["number"]: ref for ref in entrance_references(pilot, street, official=(official, conflicts))}
    for observed, record in saved.items():
        if observed not in official and observed not in conflicts:
            position = record["entrance"]
            references[observed] = {"number": observed, "point": [position["lng"], position["lat"]], "source": "verified",
                                    "facade": record.get("facade"), "addressId": record["addressId"]}
    if not area and prior and prior["status"] == "verified":
        return {**prior, "facade": prior.get("facade") or attached}
    if not area and (number in conflicts or prior and prior["status"] == "ambiguous"):
        return {"status": "ambiguous", "scanned": 0, "references": [], "entrances": [], **({"plate": attached} if attached else {})}
    if not area and not attached and not job.get("evaluate") and not job.get("dryRun"):
        review = reviewed_street_view(path, postcode, locality, street, number)
        if review:
            return {"status": "needs_evidence", "street": street, "scanned": 0, "references": [],
                    "entrances": [], "streetReview": review}

    evaluating = job.get("evaluate", False)
    use_agent = job.get("useAgent", True) and not attached
    progress_phase(job, "正在沿门前道路查找可读的门牌照片…")

    def scan(strategy):
        return scan_nearby(
            street, number, postcode, seed, area=area, scope=scope,
            references=list(references.values()), strategy=strategy, cancelled=job["cancelled"],
            allow_vision=not evaluating,
            record_view=lambda view: record_scan_view(job, view),
            report_agent=(lambda usage: record_agent_usage(job, usage)) if use_agent and not evaluating else None,
        ) or {"status": "no_coverage", "scanned": 0}

    strategy = job["strategy"] if "strategy" in job else active_strategy(path)
    scan_result = choose_scan(job, scan, {"mode": "area" if area else "address", "number": number,
                                         "neighbors": sorted(references)}, strategy) if evaluating and use_agent else scan(strategy)
    if scan_result["status"] == "cancelled" or job["cancelled"].is_set():
        return {"status": "cancelled", "scanned": 0, "entrances": []}

    nearby = area.buffer(.000035) if area is not None else None
    matches = dict(scan_result.get("matches", {}))
    if is_pilot:
        wanted = [number] if number else list(references)
        for observed in wanted:
            if observed not in matches and references.get(observed, {}).get("source") == "facade":
                indexed = lookup_batch(street, observed, postcode)
                if indexed and indexed.get("facade") and indexed["status"] == "matched":
                    matches[observed] = indexed
            elif nearby is not None and observed in official and nearby.covers(Point(official[observed]["point"])):
                gate = official[observed]
                cached = search_address_photos({"street": street, "postcode": postcode, "houseNumber": observed})
                if cached.get("addressId") == gate["addressId"] and point(cached["entrance"]).equals(Point(gate["point"])):
                    references[observed].update({field: cached[field] for field in ("facade", "viewpoint") if field in cached})
    progress_phase(job, "正在核对号码与门口位置…")
    appearance_deadline = monotonic() + 8
    attachment_tolerance = SAME_DOOR_METERS if is_pilot else SCOPED_DOOR_METERS
    for observed, result in matches.items():
        if job["cancelled"].is_set():
            return {"status": "cancelled", "scanned": 0, "entrances": []}
        entrance = point(result["entrance"])
        if observed in conflicts or nearby is not None and not nearby.covers(entrance):
            continue
        known = references.get(observed)
        verified = known is not None and known["source"] == "verified"
        if verified and Point(known["point"]).distance(entrance) * 111_320 > attachment_tolerance:
            continue
        if not job.get("dryRun") and not verified:
            result = {**result, "facade": describe_matched_facade(observed, street, result["facade"], appearance_deadline)}
        try:
            identity = None if job.get("dryRun") else persist_match(path, {"postcode": postcode, "locality": locality}, street,
                                                                    observed, result, pilot=is_pilot)
        except (ClaimConflict, ValueError):
            if not verified:
                references.pop(observed, None)
                conflicts.add(observed)
            continue
        if verified:
            references[observed] = {**known, "facade": known.get("facade") or result["facade"],
                                    "addressId": identity or known.get("addressId")}
        else:
            references[observed] = {"number": observed, "point": [entrance.x, entrance.y], "source": "facade",
                                    "facade": result["facade"], "addressId": identity}
    visible = [entry for entry in references.values()
               if entry["number"] not in conflicts and (nearby is None or nearby.covers(Point(entry["point"])))]
    if area is not None and any(entry["number"] in official for entry in visible):
        # Use the same validation and shared-roof handling as the saved map layer.
        saved_roofs = {(record["id"], record["entrance"]["lng"], record["entrance"]["lat"]): record["footprint"]
                       for record in list_map_addresses({}, path)["records"] if "footprint" in record}
        for entry in visible:
            if entry["number"] not in official:
                continue
            footprint = saved_roofs.get((entry["addressId"], *entry["point"]))
            if footprint is not None:
                entry["footprint"] = footprint
    base = {"street": street, "scanned": scan_result.get("scanned", 0), "observed": scan_result.get("observed", []),
            "status": "ambiguous" if number in conflicts else scan_result["status"],
            "references": [{key: ref[key] for key in ("number", "point", "source")} for ref in references.values()
                           if ref["number"] not in conflicts and ref["number"] != number],
            "entrances": visible if area else []}
    if "publicImagery" in scan_result:
        base["publicImagery"] = scan_result["publicImagery"]
    if area is not None and scan_result.get("plateClues"):
        base["plateClues"] = [clue for clue in scan_result["plateClues"] if clue["number"] not in references]
    if area is not None and is_pilot and not job.get("evaluate") and not job.get("dryRun"):
        excluded = conflicts | {ref["number"] for ref in references.values() if ref["source"] == "verified"}
        street_reviews = saved_views_near_selection(path, postcode, locality, street, number, area, excluded)
        if street_reviews:
            base["streetReviews"] = street_reviews
    matched = next((entry for entry in visible if entry["number"] == number), None)
    if matched and (matched.get("facade") or matched["source"] == "verified"):
        return {**base, "status": "verified" if (not area or prior or matched["source"] == "verified") else "matched",
                "entrance": coordinates(Point(matched["point"])), "facade": matched.get("facade"),
                "approachStreet": matched.get("approachStreet", street),
                **({"viewpoint": matched["viewpoint"]} if "viewpoint" in matched else {})}
    plate = scan_result.get("plate") or attached or (prior or {}).get("plate")
    if plate and base["status"] in ("no_coverage", "not_found", "matched"):
        base["status"] = "needs_evidence"
    if plate and base["status"] == "needs_evidence":
        base["stopReason"] = "needs_second_view"
    return {**base, **({"plate": plate} if plate else {})}


def stop_temporary(job):
    if "finished" not in job:
        job["cancelled"].set()
        if "browserDeadline" in job:
            job["finished"] = monotonic()


def expire_browser_jobs():
    now = monotonic()
    for job in JOBS.values():
        if job.get("browserDeadline", now) < now:
            stop_temporary(job)


def register_job(store, label, *, browser_street=False, browser_only=False, last_stop=None):
    with LOCK:
        with closing(store.connect()) as db:
            db.execute("BEGIN")
            epoch = store.control_version(db)[1]
            if store.is_held(db) or (last_stop is not None and last_stop != epoch):
                return {"status": "paused", "reason": "global_hold"}
        expire_browser_jobs()
        now = monotonic()
        for identity in list(JOBS):
            if JOBS[identity].get("finished", now) + EXPIRES < now:
                del JOBS[identity]
        if len(JOBS) >= 40:
            for identity, entry in sorted(JOBS.items(), key=lambda item: item[1].get("finished", now)):
                if "finished" in entry:
                    del JOBS[identity]
                    if len(JOBS) < 40:
                        break
        if sum("finished" not in job for job in JOBS.values()) >= CAPACITY:
            return {"status": "busy"}
        identity = uuid4().hex
        job = JOBS[identity] = {"progress": "正在确定门前道路…", "cancelled": Event(), "browserStreet": browser_street,
                                "namespace": store.namespace, "epoch": epoch, "label": label, "created": time(),
                                "google": 0 if browser_only or browser_street else None, "openai": 0}
        if browser_only:
            job.update(browserDeadline=monotonic() + EXPIRES, progress="正在查找沿街视角…")
        return {"status": "running", "jobId": identity}


def guard_temporary(store, identity, provider=None):
    # Also fence a rapid hold/release from another process sharing the ledger.
    with LOCK, closing(store.connect()) as db:
        db.execute("BEGIN")
        if store.is_held(db):
            raise SurveyPause("global_hold")
        job = JOBS.get(identity)
        if not job or job["namespace"] != store.namespace:
            raise SurveyPause("user_paused")
        if job["epoch"] != store.control_version(db)[1] or job.get("browserDeadline", float("inf")) <= monotonic():
            stop_temporary(job)
        if job["cancelled"].is_set() or "finished" in job:
            raise SurveyPause("user_paused")
        if "browserDeadline" in job:
            job["browserDeadline"] = monotonic() + EXPIRES
        if provider:
            job[provider] = (job.get(provider) or 0) + 1


def start_job(work, *, browser_street=False, browser_followup=False, label=None, inline=False):
    store = google_jobs.ledger()
    start = register_job(store, label, browser_street=browser_street)
    if start["status"] != "running":
        return start
    identity = start["jobId"]
    job = JOBS[identity]

    def execute():
        started = monotonic()
        try:
            with count_vision_dispatches(lambda: guard_temporary(store, identity, "openai")):
                result = work(job) if not job["cancelled"].is_set() else {"status": "cancelled"}
        except (CancelledError, SurveyPause):
            result = {"status": "cancelled"}
        except Exception as error:
            LOG.warning("Investigation failed: %s", type(error).__name__)
            result = {"status": "failed", "entrances": [], "scanned": 0}
        with LOCK:
            if job["cancelled"].is_set():
                result = {"status": "cancelled"}
            job.update(result={**result, "agent": job.get("engine", "local_tools"),
                               "checkedViews": list(job.get("checkedViews", {}).values()),
                               "agentUnavailable": job.get("agentUnavailable", False),
                               "usage": job.get("usage"), "elapsedMs": round((monotonic() - started) * 1000)})
            if browser_followup and result.get("status") not in ("cancelled", "verified", "failed"):
                job.update(browserDeadline=monotonic() + EXPIRES, progress="正在核对沿街视角…")
                job["result"]["browserJobId"] = identity
            else:
                job["finished"] = monotonic()
            return result

    if inline:
        return execute()
    POOL.submit(execute)
    return start


def manage_job(payload):
    store = google_jobs.ledger()
    with STREET_ACTION:
        job = JOBS.get(payload.get("jobId"))
        if not job or job["namespace"] != store.namespace:
            return {"status": "expired"}
        if payload["operation"] == "cancel":
            stop_temporary(job)
            STREET_ACTION.notify_all()
            return {"status": "cancelled"}
        if payload["operation"] == "browser-finish":
            if "browserDeadline" not in job:
                raise ValueError("这项调查不由浏览器执行。")
            if payload.get("stopped"):
                stop_temporary(job)
            job.setdefault("finished", monotonic())
            return {"status": "cancelled" if job["cancelled"].is_set() else "complete"}
        if payload["operation"] == "observe":
            step_id = payload.get("stepId")
            if not isinstance(step_id, str) or not isinstance(payload.get("observation"), dict):
                raise ValueError("Invalid street-view observation.")
            if job["cancelled"].is_set():
                return {"status": "stale"}
            delivered = job.setdefault("receivedSteps", set())
            if step_id in delivered:
                return {"status": "accepted"}
            if job.get("action", {}).get("stepId") != step_id:
                return {"status": "stale"}
            delivered.add(step_id)
            job["observation"] = payload["observation"]
            STREET_ACTION.notify_all()
            return {"status": "accepted"}
        if job["cancelled"].is_set():
            return {"status": "complete", "result": {"status": "cancelled"}}
        if "result" in job:
            return {"status": "complete", "result": job["result"]}
        return {"status": "running", "progress": job["progress"],
                **({"action": job["action"]} if "action" in job and "observation" not in job else {}),
                **({"knownEntrances": job["knownEntrances"]} if "knownEntrances" in job else {}),
                **({"surveyReports": job["surveyReports"]} if "surveyReports" in job else {}),
                "checkedViews": list(job.get("checkedViews", {}).values())}


def finish_street_walk(result, job, street, number, anchor, paths, junctions=(), area=None, buildings=(), camera_references=()):
    if (not job.get("browserStreet") or job["cancelled"].is_set() or not paths
            or result.get("status") in ("verified", "ambiguous", "outside_survey", "cancelled")
            or result.get("streetReview") or result.get("plate")):
        return result

    def exchange(action, deadline):
        with STREET_ACTION:
            if monotonic() >= deadline or job["cancelled"].is_set():
                return {"status": "cancelled" if job["cancelled"].is_set() else "timeout"}
            job["action"] = {**action, "stepId": uuid4().hex}
            STREET_ACTION.wait_for(lambda: "observation" in job or job["cancelled"].is_set(),
                                  timeout=max(0, min(19, deadline - monotonic())))
            job.pop("action", None)
            return job.pop("observation", {"status": "cancelled" if job["cancelled"].is_set() else "timeout"})

    def progress(view):
        readings = view["readings"]
        record_scan_view(job, {**view, "view": f"street-{view['view']}-{int(view['enlarged'])}"})
        if readings:
            progress_phase(job, f"街景读到 {'、'.join(readings)}，正在核对相邻门面…")

    with LOCK:
        job["progress"] = "正在沿街逐个查看门牌…"
        if area is not None:
            job["knownEntrances"] = [{key: value for key, value in entry.items() if key != "facade"}
                                     for entry in result.get("entrances", []) if entry["source"] == "verified"]
    context = {"street": street, "number": number, "anchor": anchor, "paths": paths, "junctions": junctions,
               "buildings": buildings, "references": result.get("references", []), "cameraReferences": camera_references}
    if area is not None:
        context["areaCenter"] = coordinates(area.centroid)
        context["areaBounds"] = list(area.bounds)
    walk = walk_street(context, exchange, progress, job["cancelled"], key=os.environ.get("OPENAI_API_KEY", "").strip(),
                       report_usage=lambda usage: record_agent_usage(job, usage))
    return {**result, "streetWalk": walk, **({"demoStreetVision": True} if demo_vision_enabled() else {}), **({"walkGeometry": {
        "point": [anchor["lng"], anchor["lat"]], "paths": paths, "junctions": junctions, "buildings": buildings,
    }} if area is not None and walk["views"] else {})}


def area_seed(seed, street, area):
    if not isinstance(seed, dict) or seed.get("country") != "MY" or not isinstance(seed.get("street"), str) or tokens(seed["street"]) != tokens(street):
        return None
    postcode = seed.get("postcode")
    locality = seed.get("locality") or seed.get("city")
    if not isinstance(postcode, str) or not re.fullmatch(r"[0-9]{5}", postcode) or not isinstance(locality, str):
        return None
    if point(seed.get("point")).distance(area) > .0005:
        return None
    return postcode, locality[:160]


def external_job(scope, area, selection, locate, download, job):
    street = scope["street"]
    if area is None:
        center = point(scope["point"])
        local_street = local_survey_street(street, scope["postcode"], scope["locality"])
        if local_street:
            local = search_map_address({"address": f"{scope['houseNumber']} {local_street}, {scope['postcode']}"})
            if local["status"] == "candidates":
                candidate = next(item for item in local["candidates"] if item["street"] == local_street)
                road = MultiLineString(candidate["paths"])
                seed = center if road.distance(center) <= .00035 else Point(candidate["point"])
                anchor = coordinates(road.interpolate(road.project(seed)))
                result = investigate(local_street, scope["postcode"], scope["locality"], scope["houseNumber"], None, anchor, job)
                result = finish_street_walk(result, job, local_street, scope["houseNumber"], anchor,
                                            candidate["paths"], candidate.get("junctions", []), buildings=candidate.get("buildings", []),
                                            camera_references=candidate.get("references", []))
                return {**result, "candidate": candidate}
        bounds = center.buffer(.0014, quad_segs=1).bounds
        with ThreadPoolExecutor(max_workers=2) as resources:
            building_query = resources.submit(download, bounds, "building")
            segments = download(bounds, "segment")
            buildings = building_query.result()
        lines = [segment["geometry"]["coordinates"] for segment in segments
                 if segment.get("geometry", {}).get("type") == "LineString"
                 and tokens((segment.get("properties", {}).get("names") or {}).get("primary") or "") == tokens(street)]
        if not lines or MultiLineString(lines).distance(center) > .0004:
            return {"status": "outside_survey", "scanned": 0, "entrances": []}
        merged = linemerge(MultiLineString(lines))
        roads = list(getattr(merged, "geoms", [merged]))
        paths = [list(line.coords) for line in roads]
        rings = [entry["geometry"]["coordinates"][0] for entry in buildings
                 if entry.get("geometry", {}).get("type") == "Polygon"]
    else:
        location = locate(selection)
        frontage = location.get("frontage", {})
        if frontage.get("status") != "matched" or tokens(frontage.get("name", "")) != tokens(street):
            return {"status": "outside_survey", "scanned": 0, "entrances": []}
        paths = [frontage["path"]]
        rings = [outline["geometry"]["coordinates"][0] for outline in location["footprints"]
                 if outline["geometry"]["type"] == "Polygon" and not outline.get("estimated")]
    road = MultiLineString(paths)
    metric = (scope["postcode"], *project_road(road, rings))
    result = investigate(street, scope["postcode"], scope["locality"], scope["houseNumber"], area,
                         scope["point"], job, scope=metric)
    result = finish_street_walk(result, job, street, scope["houseNumber"], scope["point"], paths, area=area, buildings=rings)
    return {**result, "candidate": {"street": street, "point": list(point(scope["point"]).coords[0]),
                                     "paths": paths, "buildings": rings}}



def address_photo_scope(address, street, seed):
    if not isinstance(street, str):
        raise ValueError("请先选择要核对门牌的街道。")
    address = address_text(address)
    scope = search_map_address({"address": address})
    if scope["status"] == "candidates":
        resolved = next((item["street"] for item in scope["candidates"] if item["street"] == street), None)
        if resolved:
            return {**{key: scope[key] for key in ("postcode", "locality", "houseNumber")}, "street": resolved}
    external = external_scope(address, seed)
    if external and tokens(external["street"]) == tokens(street):
        return external
    raise ValueError("请先核对完整街名、门牌和五位邮编。")


def store_photo_view(payload):
    if not isinstance(payload, dict):
        raise ValueError("Invalid street view.")
    scope = address_photo_scope(payload.get("address"), payload.get("street"), payload.get("seed"))
    viewpoint = camera_pose(payload.get("viewpoint"))
    position = point(viewpoint["point"])
    coverage, _, roads, *_ = survey_area()
    paths = [road["coordinates"] for road in roads if road["name"] == scope["street"]
             and scope["postcode"] == coverage["postcode"] and tokens(scope["locality"]) == tokens(coverage["locality"])]
    if paths:
        if MultiLineString(paths).distance(position) * 111_320 > 12:
            return {"status": "outside_street"}
    elif not scope.get("point") or point(scope["point"]).distance(position) * 111_320 > 80:
        return {"status": "outside_street"}
    return save_uploaded_plate_view(registry_path(), scope, payload.get("literal"), viewpoint, payload.get("photoId"))


def read_survey_frame(payload):
    if not isinstance(payload, dict):
        return read_street_frame(payload)
    frame = dict(payload)
    job_id = frame.pop("jobId", None)
    if job_id is not None and not isinstance(job_id, str):
        raise ValueError("Invalid investigation ID.")
    if not frame.get("vision"):
        return read_street_frame(frame)
    store = google_jobs.ledger()
    legacy_frame = job_id is None
    if legacy_frame:
        start = register_job(store, frame.get("street") or "街景读图", browser_only=True)
        if start["status"] != "running":
            return start
        job_id = start["jobId"]

    try:
        guard_temporary(store, job_id)
        with count_vision_dispatches(lambda: guard_temporary(store, job_id, "openai")):
            return read_street_frame(frame)
    except SurveyPause as error:
        return {"status": "paused", "reason": str(error)}
    finally:
        if legacy_frame:
            manage_job({"operation": "browser-finish", "jobId": job_id})


def survey_activity(payload):
    store = google_jobs.ledger()
    command, job_id = payload.get("command"), payload.get("jobId")
    if command in ("pause-all", "release"):
        with STREET_ACTION:
            store.hold(command == "pause-all")
            if command == "pause-all":
                for job in JOBS.values():
                    if job.get("namespace") == store.namespace and "finished" not in job:
                        stop_temporary(job)
                STREET_ACTION.notify_all()
    elif command in ("pause", "resume") and isinstance(job_id, str) and job_id.startswith("gs-"):
        store.control(job_id, resume=command == "resume")
        if command == "resume":
            google_jobs.ensure_worker(store)
    elif command == "delete" and isinstance(job_id, str) and job_id.startswith("gs-"):
        store.delete_progress(job_id)
    elif command in ("stop", "delete") and isinstance(job_id, str):
        with STREET_ACTION:
            job = JOBS.get(job_id)
            if not job or job.get("namespace") != store.namespace:
                raise ValueError("调查任务不存在。")
            active = "finished" not in job and not job["cancelled"].is_set()
            if command == "delete":
                if active:
                    raise SurveyActive("请先停止这项调查，再删除进度。")
                if not job.get("progress_hidden"):
                    with store.write() as db:
                        store.changed(db)
                    job["progress_hidden"] = True
            elif active:
                stop_temporary(job)
                with store.write() as db:
                    store.changed(db)
            STREET_ACTION.notify_all()
    elif command is not None:
        raise ValueError("不支持的调查操作。")
    with LOCK:
        result = store.activity()
        result["sampledAt"] = time()
        expire_browser_jobs()
        for identity, job in JOBS.items():
            if (job.get("namespace") != store.namespace or job.get("progress_hidden")
                    or job.get("finished", monotonic()) + EXPIRES < monotonic()):
                continue
            if job["epoch"] != result["lastStop"]:
                stop_temporary(job)
            state = "stopped" if job["cancelled"].is_set() else "complete" if "finished" in job else "running"
            result["jobs"].append({"jobId": identity, "kind": "temporary", "durable": False, "state": state,
                                   "street": job.get("label"), "progress": job["progress"], "updated": job["created"],
                                   "done": 0, "total": 0, "google": job["google"], "openai": job["openai"]})
    return result


def investigation_request(payload, parse_selection, locate, download):
    if not isinstance(payload, dict):
        raise ValueError("Invalid investigation.")
    operation = payload.get("operation")
    if operation == "survey-activity":
        return survey_activity(payload)
    if operation == "selection-photos":
        return google_jobs.selection_photos(parse_selection(payload))
    if operation == "survey-households":
        return google_jobs.survey_households(payload, parse_selection)
    if operation == "survey-household-record":
        from household_observations import saved_household_record
        return saved_household_record(google_jobs.ledger(), payload.get("slotId"))
    if operation == "survey-photo-batch":
        return google_jobs.selection_photo_batch(payload)
    if operation == "survey-photo-batch-audit":
        return google_jobs.audit_photo_batch(payload)
    if operation == "survey-photo":
        return google_jobs.selection_photo(payload)
    if operation == "survey-photo-angle-preview":
        return google_jobs.selection_photo_angle_preview(payload)
    if operation == "survey-photo-step":
        return google_jobs.selection_photo_step(payload)
    if operation == "survey-photo-retake":
        return google_jobs.selection_photo_retake(payload)
    if operation == "survey-photo-feedback":
        return google_jobs.selection_photo_feedback(payload)
    if operation == "browser-start":
        return register_job(google_jobs.ledger(), address_text(payload.get("label")), browser_only=True,
                            last_stop=payload.get("lastStop"))
    if operation in ("browser-google", "browser-finish", "poll", "cancel", "pause", "resume", "observe", "survey-review"):
        if not isinstance(payload.get("jobId"), str):
            raise ValueError("Invalid investigation ID.")
    if operation == "browser-google":
        try:
            guard_temporary(google_jobs.ledger(), payload["jobId"], "google")
            return {"status": "reserved"}
        except SurveyPause as error:
            return {"status": "paused", "reason": str(error)}
    if operation == "browser-finish":
        return manage_job(payload)
    if operation in ("poll", "cancel", "pause", "resume", "observe"):
        return google_jobs.operation(payload) if payload["jobId"].startswith("gs-") else manage_job(payload)
    if operation == "scope":
        def run_paid(enrich, fallback):
            result = start_job(lambda _: enrich(), label=payload.get("address"), inline=True)
            return fallback if result["status"] in ("busy", "paused") else result
        return investigate_address_scope(payload.get("address"), run_paid=run_paid)
    if operation == "street-frontage":
        return google_jobs.begin_frontage(payload)
    if operation == "survey-catalog":
        return {**street_catalog(), "pilotSegments":google_jobs.pilots(), "activeJobs":google_jobs.pending_jobs()}
    if operation == "survey-progress":
        if google_jobs.ledger_path().exists() and (progress := google_jobs.saved_report(payload)):
            return progress
        return saved_progress(payload)
    if operation == "survey-evidence":
        if str(payload.get("jobId","")).startswith("gs-"):
            return google_jobs.evidence(payload)
        return saved_photo(payload)
    if operation == "survey-review":
        return google_jobs.review_pilot(payload)
    if operation == "survey-area":
        return google_jobs.begin({"kind":"area"})
    if operation == "survey":
        return google_jobs.begin(google_jobs.street_spec(payload))
    def start(work):
        return start_job(work, browser_street=payload.get("browserStreet") is True,
                         browser_followup=operation == "address" and payload.get("browserFollowup") is True,
                         label=payload.get("address") or payload.get("street"))

    if operation == "address":
        text = address_text(payload.get("address"))
        scope = search_map_address({"address": text})
        seed = payload.get("seed")
        if scope["status"] == "candidates":
            candidate = next((entry for entry in scope["candidates"] if entry["street"] == payload.get("street")), None)
            if candidate is None and scope["streetSpecified"] and len(scope["candidates"])==1 and not payload.get("street"):
                candidate = scope["candidates"][0]
            if candidate is None:
                raise ValueError("Select one of the matched streets.")
            if candidate["street"] in google_jobs.inventory()[0]:
                found = next((r for r in list_map_addresses({},registry_path())["records"] if
                              (r["postcode"],r.get("surveyStreet",r["street"]),r["houseNumber"])==(scope["postcode"],candidate["street"],scope["houseNumber"])), None)
                if found:
                    detail = saved_map_entrance({"addressId":found["id"]},registry_path())
                    return {"status":"verified","sourceEngine":"google_survey","entrance":found["entrance"],
                            "viewpoint":found.get("viewpoint"),"facade":detail.get("facade"),"approachStreet":found.get("approachStreet"),
                            "houseNumber":scope["houseNumber"],"surveyProof":found.get("surveyProof"),"cached":True}
                return google_jobs.begin({"kind":"address","street":candidate["street"],"number":scope["houseNumber"]})
            if "seed" not in payload:
                prior = search_address_photos({"street": candidate["street"], "postcode": scope["postcode"],
                                               "houseNumber": scope["houseNumber"]})
                review = reviewed_street_view(registry_path(), scope["postcode"], scope["locality"], candidate["street"],
                                              scope["houseNumber"])
                if prior["status"] != "verified" and not review:
                    return {"status": "needs_seed"}
            road = MultiLineString(candidate["paths"])
            google = external_scope(text, {**seed, "houseNumber": scope["houseNumber"]}) if isinstance(seed, dict) else None
            anchor = coordinates(road.interpolate(road.project(Point(candidate["point"]))))
            if google and google["postcode"] == scope["postcode"] and tokens(google["street"]) == tokens(candidate["street"]):
                position = point(google["point"])
                if road.distance(position) <= .00035:
                    anchor = coordinates(road.interpolate(road.project(position)))
            def investigate_address(job):
                result = investigate(candidate["street"], scope["postcode"], scope["locality"], scope["houseNumber"], None, anchor, job)
                return finish_street_walk(result, job, candidate["street"], scope["houseNumber"], anchor, candidate["paths"],
                                          candidate.get("junctions", []), buildings=candidate.get("buildings", []),
                                          camera_references=candidate.get("references", []))
            return start(investigate_address)
        external = external_scope(text, seed)
        if external:
            return start(lambda job: external_job(external, None, None, locate, download, job))
        return {"status": "needs_seed"}
    if operation == "area":
        area = parse_selection(payload.get("selection"))
        street = payload.get("street")
        if not isinstance(street, str) or not 0 < len(street) <= 160:
            raise ValueError("Invalid street.")
        number = payload.get("houseNumber")
        if number is not None and (not isinstance(number, str) or not re.fullmatch(r"[0-9]{1,8}[A-Z]?", number)):
            raise ValueError("Invalid house number.")
        retry_from = payload.get("retryFrom")
        if retry_from is not None and (not isinstance(retry_from, str) or not re.fullmatch(r"gs-[0-9a-f]{32}", retry_from)):
            raise ValueError("Invalid selection investigation ID.")
        coverage, streets, roads, buildings, _ = survey_area()
        name = next((item["name"] for item in streets if any(tokens(label) == tokens(street)
                     for label in (item["name"], *item.get("aliases", ())))), None)
        if name:
            paths = [item["coordinates"] for item in roads if item["name"] == name]
            road = MultiLineString(paths)
            if road.distance(area) * 111_320 <= 32:
                if name in google_jobs.inventory()[0] and google_jobs.inventory()[3].intersects(area):
                    continue_saved = payload.get("continueSaved", False)
                    if type(continue_saved) is not bool:
                        raise ValueError("Invalid selection continuation.")
                    return google_jobs.open_selection({"kind":"selection","doorFirst":True,
                                              "doorRevision":17,
                                              **({"streetLabel": street} if tokens(street) != tokens(name) else {}),
                                              "street":name,"polygon":mapping(area.normalize()),
                                              **({"number":number} if number else {})}, retry_from=retry_from, continue_saved=continue_saved)
                def investigate_area(job):
                    result = investigate(name, coverage["postcode"], coverage["locality"], number, area, coordinates(area.centroid), job)
                    crossings = road.intersection(MultiLineString([item["coordinates"] for item in roads if item["name"] != name]))
                    junctions = [[item.x, item.y] for item in getattr(crossings, "geoms", [crossings])
                                 if item.geom_type == "Point" and not item.is_empty]
                    return finish_street_walk(result, job, name, number, coordinates(area.centroid), paths, junctions, area,
                                              buildings_near_street(road, buildings) if job.get("browserStreet") else ())
                return start(investigate_area)
        context = area_seed(payload.get("seed"), street, area)
        if context:
            postcode, locality = context
            scope = {"postcode": postcode, "locality": locality, "street": street, "houseNumber": number,
                     "point": coordinates(area.centroid)}
            return start(lambda job: external_job(scope, area, payload["selection"], locate, download, job))
        return {"status": "needs_seed"}
    raise ValueError("Invalid investigation operation.")
