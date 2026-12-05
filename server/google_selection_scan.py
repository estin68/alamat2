"""Photograph each proposed doorway before spending requests on closer or independent views."""
import json
import math
import os
from copy import deepcopy
from time import monotonic

from shapely import transform
from shapely.geometry import LineString, Point, shape
from shapely.ops import nearest_points

from facade_scan_agent import drive_scan
from google_selection_reader import FIELD_OF_VIEW, frame_result, keep_unassigned_reading, plate_number, plate_text, read_selection_view
from google_survey_capture import StreetClient, azimuth, center, image_ray, make_pose, pose_id, read_door_frame, shifted
from google_survey_scan import evaluate, gather_observations, read_row, segment_report
from house_number_vision import VisionError, count_vision_dispatches
from street_survey import angular_gap, road_position


def selection_aims(route, span, selection):
    index, start, end = span
    road = route.road.geoms[index]
    local = transform(selection, route.project, interleaved=False)
    doors = []
    for roof in route.roofs:
        anchor = roof.representative_point()
        line, station, side = road_position(route.road, anchor)
        if not line.equals(road) or not start <= station < end or not local.covers(anchor):
            continue
        stations = [road.project(Point(xy)) for xy in roof.exterior.coords]
        if max(stations) - min(stations) > 11:
            continue
        foot = road.interpolate(station)
        edge = nearest_points(roof, foot)[0]
        if 3 <= edge.distance(foot) <= 23 and local.covers(edge):
            doors.append((station, side, edge))

    # Missing or shared roofs still get a frontage sweep. A sample is a camera aim, not a counted home.
    count = max(1, math.ceil((end - start) / 6.5))
    samples = []
    for i in range(count):
        station = start + (i + .5) * (end - start) / count
        foot = road.interpolate(station)
        bearing = azimuth(road.interpolate(max(0, station - 1)), road.interpolate(min(road.length, station + 1)))
        for side in (1, -1):
            cross = LineString([shifted(foot, bearing - side * 90, distance) for distance in (3, 20)])
            frontage = local.intersection(cross)
            if frontage.length < 2 or any(s == side and abs(station - pos) < 3.8 for pos, s, _ in doors):
                continue
            aim = nearest_points(frontage, shifted(foot, bearing - side * 90, 8))[0]
            samples.append((station, side, aim))
    return sorted(doors + samples, key=lambda item: (item[0], item[1]))


def camera_view(route, stop, aim, *, height=None, door_ocr=False):
    camera = route.point(stop)
    distance = camera.distance(aim)
    field = FIELD_OF_VIEW if door_ocr else max(30, min(70, round(math.degrees(2 * math.atan2(4.2, distance)))))
    pitch = (-6.5 if door_ocr else -5) if height is None else math.degrees(math.atan2(height, distance))
    return make_pose(stop, azimuth(camera, aim), pitch, field)


def frontage_angle_band(line, camera, aim):
    along = abs(line.project(camera) - line.project(aim))
    angle = math.degrees(math.asin(min(1, along / max(.01, camera.distance(aim)))))
    return "frontal" if angle < 25 else "oblique" if angle < 50 else "side"


def setup_selection(route, span, selection, state, client, checkpoint, *, door_ocr=False, frontages=None, planned_aims=None,
                    view_history=None):
    road = route.road.geoms[span[0]]
    if frontages:
        aims = frontages.targets[tuple(span)]
    elif planned_aims is not None:
        # Use the same frozen household targets when resuming the first pass.
        aims = [(a["station"], a["side"], route.point(a), a["candidateId"]) for a in planned_aims]
    else:
        aims = [(*entry, None) for entry in selection_aims(route, span, selection)]
    stops = state.setdefault("stops", {})
    sampled = state.setdefault("sampled", [])
    stations = {round(pos / 8) * 8 for pos, _, _, _ in aims}
    if any(t.get("doorAim") for t in planned_aims or ()):
        stations.update(round(t["station"], 1) for t in planned_aims)
    if stations:
        stations.update([min(stations) - 8, max(stations) + 8])
    for station in sorted({max(0, min(road.length, s)) for s in stations}):
        if station in sampled:
            continue
        xy = route.coordinate(road.interpolate(station))
        stop = client.metadata(f"{xy['lat']},{xy['lng']}")
        if stop and road.distance(route.point(stop)) <= 8:
            stops[stop["pano"]] = stop
        sampled.append(station)
        checkpoint()

    targets = []
    plans = {a["candidateId"]: a for a in planned_aims or []}
    for _, side, aim, candidate in aims:
        plan = plans.get(candidate, {})
        subject = route.point({"point": plan["plateAim"]}) if plan.get("plateAim") else aim
        available = [s for s in stops.values() if route.point(s).distance(subject) <= 23]
        prior = set(plan.get("priorPanos", []))
        plate_panos = set(plan.get("platePanos", []))
        def preference(stop):
            camera = route.point(stop)
            band = frontage_angle_band(road, camera, subject)
            score = (view_history or {}).get(band, 0)
            return stop["pano"] in plate_panos, stop["pano"] in prior, -score, camera.distance(subject)
        nearest = min(available, key=preference, default=None)
        pose = None
        known = frontages.preferred_views.get(candidate) if frontages else None
        if known:
            preferred = state.setdefault("preferredStops", {})
            if candidate not in preferred:
                point = known["point"]
                preferred[candidate] = client.metadata(f"{point['lat']},{point['lng']}", 5)
                checkpoint()
            stop = preferred[candidate]
            if stop and route.point(stop).distance(route.point(known)) <= 3 and road.distance(route.point(stop)) <= 8:
                stops[stop["pano"]] = stop
                pose = make_pose(stop, known["heading"], known["pitch"], FIELD_OF_VIEW)
        if nearest and pose is None:
            pose = camera_view(route, nearest, subject, door_ocr=door_ocr)
            if plan.get("doorAim"):
                camera = route.point(nearest)
                interior = route.point({"point": plan["doorAim"]})
                center_aim = subject if plate_panos else LineString([aim, interior]).interpolate(.5, normalized=True)
                # Near the kerb, a fixed field clips one gatepost and the sheltered door behind it.
                field = min(78, max(FIELD_OF_VIEW, round(math.degrees(2 * math.atan2(4.6, max(1, camera.distance(aim)))))))
                pose = make_pose(nearest, azimuth(camera, center_aim), pose["pitch"], field)
        if pose:
            targets.append({"id": len(targets), "side": side, "aim": route.coordinate(aim),
                            "candidateId": candidate, "mode": "first", "pose": pose,
                            **({"slotId": plan["slotId"]} if plan.get("slotId") else {})})
    state.update(initialized=True, targets=targets)
    checkpoint()


def point_on_row(line, aim, camera, heading):
    forward = shifted(camera, heading, 30)
    corridor = line.buffer(line.distance(aim)).boundary.intersection(LineString([camera, forward]))
    points = [p for p in getattr(corridor, "geoms", (corridor,)) if p.geom_type == "Point" and not p.is_empty]
    return min(points, key=aim.distance, default=None)


def selection_display_point(route, span, local, pose, target, bearing):
    aim = route.point({"point": target})
    line, station, side = road_position(route.road, aim)
    point = point_on_row(line, aim, route.point(pose), bearing)
    if point is None:
        return None
    gate_line, gate_station, gate_side = road_position(route.road, point)
    if (gate_line.equals(line) and gate_side == side and abs(gate_station - station) <= 6
            and span[1] - 1 <= gate_station <= span[2] + 1 and local.covers(point)):
        return route.coordinate(point)


def recover_selection_reads(route, selection, tasks, existing_numbers):
    """Recover a displayed reading from a complete inscription stored before the parser changed."""
    local = transform(selection, route.project, interleaved=False)
    recovered = {}
    for task in tasks:
        span = json.loads(task["span"])["span"]
        for shot in json.loads(task["work"]).get("shots", {}).values():
            reading = shot["read"]
            detail = reading.get("detail") or {}
            if detail.get("reason") != "format_rejected" or reading["marks"] or not reading.get("digest"):
                continue
            bounds = detail.get("inscription")
            if not bounds or not shot.get("aim"):
                continue
            literal = plate_text(detail.get("rawText"), route.street)
            parsed = plate_number(literal, route.street)
            if not parsed or parsed[0] in existing_numbers:
                continue
            pose = shot["pose"]
            restored = frame_result(pose, reading["digest"], None, None, *parsed, literal, bounds, reading["reader"])
            mark = restored["marks"][0]
            position = selection_display_point(route, span, local, pose, shot["aim"], mark["angle"][0])
            if position:
                mark["displayPoint"] = position
                recovered[(pose_id(pose), literal, reading["digest"])] = {**shot, "read": restored}
    observations, _ = gather_observations(route, recovered)
    return [read_row(number, items, "needs_views") for number, items in observations.items() if len(items) == 1]


def photograph(route, span, local, action, client, reserve, state, *, closeup=None, gate_box=None, door_ocr=False,
               frontages=None, wide_first=False, verify_context=False, checkpoint=None, resume_key=None):
    pose = action["pose"]
    key = resume_key or pose_id(pose)
    failure = {"marks": [], "focus": [], "gates": []}
    wide_capture = []

    def located(actual_pose, actual_read):
        keep_unassigned_reading(actual_pose, actual_read, route.street)
        # A ray to the row is a display position, not proof of entrance ownership.
        if not frontages:
            for mark in actual_read["marks"]:
                bearing = mark["gate"]["heading"] if mark["gate"] else mark["angle"][0]
                mark["displayPoint"] = selection_display_point(route, span, local, actual_pose, action["aim"], bearing)
            outside = [mark for mark in actual_read["marks"] if not mark.get("displayPoint")]
            if outside:
                actual_read["unlocatedMarks"] = outside
            actual_read["marks"] = [mark for mark in actual_read["marks"] if mark.get("displayPoint")]
        return actual_read

    def save_wide(wide_pose, wide_read):
        wide_capture.append((wide_pose, wide_read))
        if isinstance(client, StreetClient):
            client.remember_photo(wide_pose, wide_read.get("digest"))
        state["shots"][key] = {**action, "pose": wide_pose, "read": located(wide_pose, deepcopy(wide_read)),
                               "viewRole": "wide_retry" if action["mode"] in ("wide_retry", "alternate") else "wide",
                               "doorVisible": bool(wide_read.get("door") or wide_read.get("visibleDoor")), "sourceMode": action["mode"]}
        if not wide_read["marks"]:
            state["shots"][key]["detailPending"] = True
        if checkpoint:
            checkpoint()

    try:
        with count_vision_dispatches(lambda: reserve("vision")):
            if door_ocr:
                options = {"verify_context": True} if verify_context else {}
                if resume_key:
                    options["saved_wide"] = deepcopy(state["shots"][key]["read"])
                pose, reading = read_selection_view(
                    client, pose, route.street, os.environ.get("OPENAI_API_KEY"),
                    on_wide=save_wide if wide_first else None, wide_first=wide_first, **options)
            else:
                frame = client.image(pose)
                if not frame:
                    if not closeup:
                        state["shots"][key] = {**action, "read": {**failure, "state": "no_image"}}
                    return
                reading = read_door_frame(frame, pose, route.street, lambda: None, closeup=closeup, gate_box=gate_box)
    except VisionError:
        if wide_capture:
            pose, reading = wide_capture[0]
        elif not closeup:
            state["shots"][key] = {**action, "read": {**failure, "state": "vision_failed"}}
            return
        else:
            return

    if wide_capture:
        wide_pose, wide_read = wide_capture[0]
        state["shots"][key].pop("detailPending", None)
        if reading is not wide_read and reading.get("digest"):
            detail_key = pose_id(pose)
            if detail_key != key:
                if isinstance(client, StreetClient):
                    client.remember_photo(pose, reading["digest"])
                state["shots"][detail_key] = {**action, "mode": "detail", "pose": pose,
                                               "read": located(pose, reading), "viewRole": "detail",
                                               "sourceMode": action["mode"]}
        return

    reading = located(pose, reading)
    if closeup:
        previous = state["shots"][key]["read"]
        if reading["marks"]:
            previous.update(marks=reading["marks"], gates=reading["gates"], focus=[], digest=reading["digest"])
        return
    state["shots"][key] = {**action, "pose": pose, "read": reading}


def alternate_view(route, aim, pose, stops, used, plate=None, *, door_ocr=False):
    origin = route.point(pose)
    heading = azimuth(origin, aim)
    options = []
    for stop in stops.values():
        camera = route.point(stop)
        if stop["pano"] in used or not 3 <= origin.distance(camera) <= 24 or camera.distance(aim) > 23:
            continue
        if 15 <= angular_gap(heading, azimuth(camera, aim)) <= 105:
            options.append(stop)
    next_stop = min(options, key=lambda stop: route.point(stop).distance(aim), default=None)
    if next_stop is None:
        return None
    if plate:
        line, _, _ = road_position(route.road, aim)
        yaw, pitch = plate["angle"]
        location = point_on_row(line, aim, origin, yaw)
        if location is not None and location.distance(aim) <= 4:
            focus = LineString([aim, location]).interpolate(.7, normalized=True)
            height = origin.distance(location) * math.tan(math.radians(pitch))
            return camera_view(route, next_stop, focus, height=height, door_ocr=door_ocr)
    return camera_view(route, next_stop, aim, door_ocr=door_ocr)


def refine_frontage(route, span, local, target, state, client, reserve, checkpoint, frontages, photograph_options):
    first = state["shots"][pose_id(target["pose"])]
    reading = first["read"]
    detail = reading.get("detail") or {}
    first_clue = ({"angle": image_ray(first["pose"], *center(detail["plaque"]))}
                  if detail.get("plaque") and not detail.get("relocated") else None)
    prior = [s for s in state["shots"].values() if s["id"] == target["id"] and s["mode"] == "alternate"]
    tried = {first["pose"]["pano"], *(s["pose"]["pano"] for s in prior)}

    def latest_plate():
        for shot in reversed(list(state["shots"].values())):
            for mark in shot["read"]["marks"]:
                if (not shot["read"].get("unassignedPlate") and not mark.get("rawLiteral")
                        and (mark.get("candidateId") or shot.get("candidateId")) == target["candidateId"]):
                    return shot, mark
        return first, None

    _, initial_lead = latest_plate()
    if not (initial_lead or first_clue or reading.get("gates") or reading.get("door")):
        return

    def steps():
        for _ in range(max(0, 2 - len(prior))):
            source, lead = latest_plate()
            number = lead["number"] if lead else None
            clue = lead or first_clue
            aim = route.point({"point": (lead or {}).get("displayPoint") or target["aim"]})
            rows, _ = evaluate(route, span, None, state, client, with_gates=False,
                               numbers={number}, frontages=frontages) if number else ([], [])
            if any(r["status"] == "paired" and r.get("candidateId") == target["candidateId"] for r in rows):
                return
            options = []
            used = tried | {source["pose"]["pano"]}
            for _ in range(2):
                pose = alternate_view(route, aim, source["pose"], state["stops"], used, clue, door_ocr=True)
                if not pose:
                    break
                used.add(pose["pano"])
                if pose_id(pose) not in state["shots"]:
                    options.append(pose)
            if not options:
                return
            choice = yield {"views": [{"view": i, "canEnlarge": False, "canRevisitPlate": bool(clue),
                                       "distance": round(route.point(pose).distance(aim), 1),
                                       "bearing": pose["heading"]} for i, pose in enumerate(options)],
                            "recommended": 0, "status": "need_independent_view" if lead else "need_clearer_view"}
            pose = options[choice[0] if choice else 0]
            photograph(route, span, local, {**target, "mode": "alternate", "pose": pose,
                                            "aim": route.coordinate(aim)}, client, reserve, state, **photograph_options)
            tried.add(pose["pano"])
            checkpoint()

    # The first frame and automatic zoom are deterministic. The SDK chooses when multiple
    # alternate poses are useful without sending a known number from the address registry.
    drive_scan(steps(), None, monotonic() + 115, os.environ.get("OPENAI_API_KEY") if not initial_lead else None,
               lambda _: None, before_request=lambda: reserve("agent"))


def scan_selection(route, spec, span, state, client, reserve, checkpoint, *, refine, frontages=None):
    selection = shape(spec["polygon"]) if not frontages else route.boundary
    local = transform(selection, route.project, interleaved=False)
    door_ocr = spec.get("doorRevision", 0) >= 3
    photograph_options = {"door_ocr": door_ocr, "frontages": frontages,
                          "wide_first": spec.get("doorRevision", 0) >= 14, "checkpoint": checkpoint}
    if spec.get("doorRevision", 0) >= 15:
        photograph_options["verify_context"] = True
    state.setdefault("shots", {})
    if not state.get("initialized"):
        setup_selection(route, span, selection, state, client, checkpoint,
                        planned_aims=spec.get("frontageAims"), door_ocr=door_ocr, frontages=frontages,
                        view_history=spec.get("viewHistory"))
    for key, shot in list(state["shots"].items()):
        if shot.get("detailPending"):
            action = {field: shot[field] for field in ("id", "side", "candidateId", "slotId", "aim", "mode", "pose") if field in shot}
            photograph(route, span, local, action, client, reserve, state, resume_key=key, **photograph_options)
            checkpoint()
    if not refine:
        for target in state["targets"]:
            first_key = pose_id(target["pose"])
            if first_key not in state["shots"]:
                photograph(route, span, local, target, client, reserve, state, **photograph_options)
                checkpoint()
            first = state["shots"].get(first_key)
            if (photograph_options["wide_first"] and first and not first.get("doorVisible")
                    and not any(shot["id"] == target["id"] and shot["mode"] == "wide_retry"
                                for shot in state["shots"].values())):
                aim = route.point({"point": target["aim"]})
                retry = alternate_view(route, aim, first["pose"], state["stops"],
                                       {shot["pose"]["pano"] for shot in state["shots"].values()
                                        if shot["id"] == target["id"]}, door_ocr=True)
                if retry and pose_id(retry) not in state["shots"]:
                    photograph(route, span, local, {**target, "mode": "wide_retry", "pose": retry},
                               client, reserve, state, **photograph_options)
                    checkpoint()
        state["firstPassDone"] = True
        return None

    handled = state.setdefault("handled", [])
    processed = set(handled)
    for target in state["targets"]:
        if target["id"] in processed:
            continue
        if frontages:
            refine_frontage(route, span, local, target, state, client, reserve, checkpoint, frontages, photograph_options)
            handled.append(target["id"])
            checkpoint()
            continue
        key = pose_id(target["pose"])
        first_shot = state["shots"][key]
        first = first_shot["read"]
        if not door_ocr and not first["marks"] and first["focus"] and not first.get("zoomTried"):
            hint = first["focus"][0]
            # Inspect the crop from the current download at this exact pose. The stored digest follows the image read.
            photograph(route, span, local, target, client, reserve, state, closeup=hint["box"], gate_box=hint["gate"])
            first["zoomTried"] = True
            checkpoint()
        target_shots = [shot for shot in state["shots"].values() if shot["id"] == target["id"]]
        lead_shot, lead = next(((shot, mark) for shot in reversed(target_shots) if not shot["read"].get("unassignedPlate")
                                for mark in shot["read"]["marks"] if not mark.get("rawLiteral")), (first_shot, None))
        aim_plate = lead
        detail = first.get("detail") or {}
        if not aim_plate and detail.get("plaque") and not (detail.get("relocated") or first.get("unassignedPlate")):
            aim_plate = {"angle": image_ray(first_shot["pose"], *center(detail["plaque"]))}
        number = lead["number"] if lead else None
        aim = route.point({"point": lead["displayPoint"] if lead else target["aim"]})
        tried = {shot["pose"]["pano"] for shot in target_shots}
        prior = [s for s in state["shots"].values() if s["id"] == target["id"] and s["mode"] == "alternate"]
        tried.update(s["pose"]["pano"] for s in prior)
        existing = [m for s in state["shots"].values() for m in s["read"]["marks"] if m["number"] == number]
        # Sweep images sometimes already contain two independent reads of this door.
        rows, _ = evaluate(route, span, selection, state, client, with_gates=False, numbers={number}) if len(existing) > 1 else ([], [])
        confirmed = any(row["status"] == "paired" for row in rows)
        attempts = len(prior)
        allowed = 2 if lead else int(not door_ocr or bool(first["focus"]))
        while not confirmed and attempts < allowed and first["state"] != "vision_failed":
            alternate = alternate_view(route, aim, lead_shot["pose"], state["stops"], tried, aim_plate, door_ocr=door_ocr)
            if not alternate or pose_id(alternate) in state["shots"]:
                break
            photograph(route, span, local, {**target, "aim": route.coordinate(aim), "mode": "alternate",
                                            "pose": alternate}, client, reserve, state, **photograph_options)
            tried.add(alternate["pano"])
            attempts += 1
            checkpoint()
            if number and attempts == 1:
                rows, _ = evaluate(route, span, selection, state, client, with_gates=False, numbers={number})
                confirmed = any(row["status"] == "paired" for row in rows)
        handled.append(target["id"])
        checkpoint()
    doors, gates = evaluate(route, span, selection, state, client, with_gates=False, frontages=frontages)
    return segment_report(route, span, state, doors, gates)
