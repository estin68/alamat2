"""Run one resumable street segment. Only camera references and observations enter SQLite."""
import math
import json
import os
from collections import Counter, defaultdict
from itertools import combinations
from threading import Event
from time import monotonic

from PIL import ImageDraw
from shapely.geometry import Point, shape

from facade_index import entrance_pair, jpeg_image, preview
from facade_scan_agent import drive_scan
from facade_transcription import overlaps, read_focused_plate
from google_selection_reader import gate_reference, plate_text, read_plate_closeup
from google_survey_capture import (SIZE, azimuth, center, followups, gate_pixels, image_ray, make_pose,
                                   pose_id, read_shot, restored_owner, shifted)
from house_number_vision import VisionError, count_vision_dispatches
from street_survey import camera_cells, compare_marks, in_segment, road_position, route_cells, verify_number


def capture_for(pose, digest, bounds):
    return {"pose": pose, "digest": digest, "bounds": list(bounds)}


def gate_capture(gate):
    left, top, right, bottom = gate["box"]
    if gate.get("wholeOpening"):
        return {"capture": {**capture_for(gate["pose"], gate["digest"], gate["box"]), "plaqueBox": gate.get("plaqueBox")}}
    x, y = (left + right)/2, top + (bottom-top)*.55
    edge = min(12, (right-left)/4, (bottom-top)/4)
    return {"capture": capture_for(gate["pose"], gate["digest"], (x-edge,y-edge,x+edge,y+edge))}


def capture_pair_key(captures):
    return "|".join(sorted(ref["digest"] + str(tuple(round(n, 1) for n in ref["bounds"])) +
                           str(tuple(round(n, 1) for n in ref.get("plaqueBox") or ())) for ref in captures))


def compare_captures(client, memory, facade, image_match=None):
    captures = [item["capture"] for item in facade["photos"]]
    key = capture_pair_key(captures)
    if key not in memory:
        photos = []
        plaques = []
        for ref in captures:
            frame = client.image(ref["pose"])
            if not frame or ref["digest"] != frame[1]:
                return False
            photo = preview(frame[0], ref["bounds"])
            if ref.get("plaqueBox"):
                plaques.append(preview(frame[0], ref["plaqueBox"]))
                with frame[0].copy() as scene:
                    draw = ImageDraw.Draw(scene)
                    draw.rectangle(ref["bounds"], outline=(249, 200, 30), width=2)
                    draw.rectangle(ref["plaqueBox"], outline=(235, 42, 25), width=2)
                    photo["scene"] = jpeg_image(scene)
            photos.append(photo)
        matched = compare_marks({"photos": photos}) and (not any("plaqueBox" in c for c in captures) or
                  len(plaques) == len(photos) and compare_marks({"photos": plaques}))
        if not matched and image_match:
            try:
                matched = image_match(photos)
            except VisionError:
                pass
        memory[key] = matched
    return memory[key]


def gather_observations(route, shots):
    numbers, gates = defaultdict(list), []
    for shot in shots.values():
        pose = shot["pose"]
        read = shot["read"]
        if not read.get("digest"):
            continue
        common = {"point": route.point(pose), "pano": pose["pano"], "digest": read["digest"],
                  "capturedAt": pose.get("date"), "source": "Google Street View", "pose": pose}
        inner = read.get("contextDoor")
        if inner is None and read.get("door"):
            inner = capture_for(pose, read["digest"], read["door"])
        inner_door = {"capture": inner, "heading": image_ray(inner["pose"], *center(inner["bounds"]))[0]} if inner else None
        for index, item in enumerate(read["marks"]):
            gate = item["gate"]
            numbers[item["number"]].append({**common, "literal": item["literal"], "physical": True, "coded": item["coded"],
                "appearance": item["appearance"], "heading": item["angle"][0], "gateHeading": gate["heading"] if gate else None,
                "gateEvidence": gate_capture(gate) if gate else None, "gateRef": gate, "photoId": f"{pose_id(pose)}:{index}",
                "capture": capture_for(pose, read["digest"], item["box"]), "displayPoint": item.get("displayPoint"),
                "reader": item.get("reader"), "innerDoorEvidence": inner_door,
                "candidateId": item.get("candidateId"),
                "requireInnerDoor": item.get("requireInnerDoor", bool(item.get("reader"))),
                "rawLiteral": item.get("rawLiteral")})
        if shot["mode"] != "tight":
            for box in read["gates"]:
                l, t, r, b = gate_pixels(box)
                if l < 5 or r > SIZE-5 or b >= SIZE-3:
                    continue
                gate = {**common, "heading": image_ray(pose,(l+r)/2,b)[0]}
                gate.update(gate_capture({"pose":pose,"digest":read["digest"],"box":[l,t,r,b]}))
                gates.append(gate)
    return numbers, gates


def evaluate(route, segment, selection, state, client, *, with_gates, numbers=None, frontages=None,
             row_side=None, image_match=None):
    reads, gates = gather_observations(route,state["shots"])
    result = []
    matches = state.setdefault("matches", {})
    def compare(facade):
        return compare_captures(client, matches, facade, image_match)
    def inside(point):
        return (route.boundary.covers(Point(*route.coordinate(point).values())) and in_segment(route.road, point, segment)
                and (selection is None or selection.covers(Point(*route.coordinate(point).values()))))
    for number, items in reads.items():
        if numbers is not None and number not in numbers:
            continue
        # The scoped row has explicit visual opening anchors. Its fragmented roof cells are
        # checked after locating the entrance and cannot supply a depth for either sightline.
        footprints = [] if row_side else [cell[-1] for cell in frontages.cells.values()] if frontages else route.roofs
        reason, pair = verify_number(items, route.road, footprints, route.project, route.coordinate, route.boundary,
                                     route.street, segment, Event(),route.neighbors,image_match=compare,strict_street=True,
                                     surveyed_openings=bool(row_side))
        if reason in ("outside_segment","outside_boundary") and not items[0].get("displayPoint"):
            continue
        by_id = {item["photoId"]:item for item in items}
        row = read_row(number, items, reason)
        if row_side:
            views = {i["pano"]: {"plate": i["capture"], "gate": i["gateRef"]} for i in items
                     if not i.get("rawLiteral") and i["literal"] == row["literal"]}
            row["observations"] = list(views.values())[:3]
        if pair:
            point, facade, ids = pair
            if not inside(point):
                continue
            observed = [by_id[i] for i in ids]
            if frontages:
                if row_side and road_position(route.road, point)[2] != row_side:
                    continue
                # A measured entrance can only bind to a mapped, confirmed outline. An estimated
                # fragment may overlap the correct building and still be the wrong household box.
                owner = frontages.owner(point)
                if owner and owner.startswith("saved/"):
                    row["candidateId"] = owner
                else:
                    row.pop("candidateId", None)
            row.update(status="paired", reason=None, point=route.coordinate(point),
                       literal=facade["literal"], side=road_position(route.road,point)[2],
                       outlineStatus=facade.get("outlineStatus","supported"),
                       evidence=[{"literal":item["literal"], "plate":item["capture"], "gate":item["gateRef"],
                                  **({"innerDoor": item["innerDoorEvidence"]["capture"]} if item["innerDoorEvidence"] else {})}
                                 for item in observed],
                       viewpoint=viewpoint(observed[0]), appearance=facade.get("appearance"))
        result.append(row)
    for a,b in combinations((r for r in result if r.get("point")),2):
        if route.point(a).distance(route.point(b)) <= 2:
            for r in (a,b):
                r.update(status="conflict", reason="conflict")
    positions = []
    if with_gates:
        for a,b in combinations(gates,2):
            if a["point"].distance(b["point"]) > 30:
                continue
            p = entrance_pair(a,b,route.road,route.roofs)
            if p is not None and inside(p) and all(p.distance(q)>2 for q in positions) and compare({"photos":[a,b]}):
                positions.append(p)
    return result, [route.coordinate(p) for p in positions]


def join_adjacent_reads(route, spec, span, state, previous, part, client, *, frontages=None):
    """A second viewpoint may lie just across a checkpoint boundary."""
    current = {m["number"] for s in state["shots"].values() for m in s["read"]["marks"]}
    if not current:
        return
    merged = dict(state["shots"])
    relevant = set()
    low,high = span[1:]
    for task in previous:
        other = json.loads(task["span"])["span"]
        if not task["result"] or other[0]!=span[0] or other[1]>span[2]+20 or other[2]<span[1]-20:
            continue
        shots = json.loads(task["work"]).get("shots",{})
        shared = current.intersection(m["number"] for s in shots.values() for m in s["read"]["marks"])
        if shared:
            relevant.update(shared)
            merged.update(shots)
            low,high = min(low,other[1]),max(high,other[2])
    if relevant:
        combined = {"shots":merged,"matches":state.setdefault("matches",{})}
        selection = shape(spec["polygon"]) if spec.get("polygon") else None
        rows,_ = evaluate(route,[span[0],low,high],selection,combined,client,with_gates=False,numbers=relevant,frontages=frontages)
        updates = {r["number"]:r for r in rows if r["status"] in ("conflict","paired")}
        part["doors"] = [r for r in part["doors"] if r["number"] not in updates]+list(updates.values())


def viewpoint(observation):
    pose = observation["pose"]
    gate = observation["gateRef"]
    if gate:
        pose = gate["pose"]
        yaw,pitch = image_ray(pose,*center(gate["box"]))
    else:
        yaw,pitch = observation["heading"],pose["pitch"]
    return {"pano":pose["pano"],"point":pose["point"],"heading":yaw%360,"pitch":pitch,"zoom":1.5}


def read_row(number, observations, reason):
    lead = min(observations, key=lambda item: bool(item.get("rawLiteral")))
    owners = {item.get("candidateId") for item in observations}
    owner = lead.get("candidateId") if len(owners) == 1 else None
    return {"number": number, "literal": lead["literal"], "status": "conflict" if reason == "conflict" else "read", "reason": reason,
            "cameras": len({item["pano"] for item in observations}), "viewpoint": viewpoint(lead),
            "reading": lead["capture"], "displayPoint": lead.get("displayPoint"),
            **({"readingGate": lead["gateRef"]} if (lead.get("gateRef") or {}).get("wholeOpening") else {}),
            **({"candidateId": owner} if owner else {}),
            **({"rawLiteral": lead["rawLiteral"]} if lead.get("rawLiteral") else {}),
            "readers": sorted({item["reader"] for item in observations if item.get("reader")})}


def setup_segment(route, span, state, client, checkpoint, seed, selection):
    index, low, high = span
    line = route.road.geoms[index]
    stops = state.setdefault("stops",{})
    if seed and line.distance(route.point(seed)) <= 8 and low-9 <= line.project(route.point(seed)) <= high+9:
        stops[seed["pano"]] = seed
    samples = state.setdefault("sampled",[])
    count = max(2,math.ceil((high-low+12)/6))
    for i in range(count+1):
        if i in samples:
            continue
        station = min(line.length, max(0,low-6+(high-low+12)*i/count))
        xy = route.coordinate(line.interpolate(station))
        stop = client.metadata(f"{xy['lat']},{xy['lng']}")
        if stop and line.distance(route.point(stop)) <= 8 and low-10 <= line.project(route.point(stop)) <= high+10:
            stops[stop["pano"]] = stop
        samples.append(i)
        checkpoint()
    actions = state.setdefault("queue",[])
    slots = max(1,math.ceil((high-low)/9))
    for i in range(slots):
        station = low+(i+.5)*(high-low)/slots
        point = line.interpolate(station)
        tangent = azimuth(line.interpolate(max(0,station-1)),line.interpolate(min(line.length,station+1)))
        nearest = sorted(stops.values(),key=lambda s:route.point(s).distance(point))
        if not nearest or route.point(nearest[0]).distance(point)>19:
            continue
        for side in (1,-1):
            aim = shifted(point,tangent-side*90,9)
            if selection is not None and selection.distance(Point(*route.coordinate(aim).values())) > .00012:
                continue
            src = nearest[0]
            actions.append({"side":side,"station":station,"mode":"wide","rank":3,
                            "pose":make_pose(src,azimuth(route.point(src),aim),-5,60)})
    state["initialized"]=True
    checkpoint()


def search_distances(route, target, shots, actions):
    """Use physically read neighbors only to rank the next look on an uninterrupted road side."""
    if not target or not target.isdigit():
        return {}
    anchors = defaultdict(list)
    for shot in shots.values():
        pose = shot["pose"]
        for mark in shot["read"]["marks"]:
            if not mark["number"].isdigit() or mark.get("rawLiteral"):
                continue
            heading = mark["angle"][0]
            aim = shifted(route.point(pose),heading,route.depth(pose,heading))
            line,station,side = road_position(route.road,aim)
            anchors[side].append((int(mark["number"]),station,line))
    result = {}
    for action in actions:
        pose = action["pose"]
        line,_,_ = road_position(route.road,route.point(pose))
        station = action["station"]
        known = [(n,s) for n,s,road in anchors[action["side"]] if line.equals(road) and
                 not any(line.distance(j)<1 and min(s,station)<line.project(j)<max(s,station) for j in route.junctions)]
        if not known:
            continue
        parity = [(n,s) for n,s in known if (n-int(target))%2==0]
        guesses = []
        for (n1,s1),(n2,s2) in combinations(parity,2):
            if n1 == n2 or abs(s2-s1)<3:
                continue
            scale = (s2-s1)/(n2-n1)
            if 1 <= abs(scale) <= 12:
                guesses.append(s1+(int(target)-n1)*scale)
        if guesses:
            # Contradictory directions provide no basis for narrowing the sweep.
            if max(guesses)-min(guesses) <= 18:
                result[pose_id(pose)] = abs(station-sum(guesses)/len(guesses))
        elif parity:
            result[pose_id(pose)] = min(abs(station-s) for _,s in parity)
    return result


def inspect_street_view(client, action, street):
    """Use adaptive framing for a calibrated plaque, keeping the street survey's reread and gate checks."""
    pose = action["pose"]
    context = action.get("context") or {}
    plaque = context.get("plate")
    if action["mode"] == "tight" and plaque and context["pose"]["pano"] == pose["pano"]:
        wide = client.image(context["pose"])
        if wide and wide[1] == context["digest"]:
            key = os.environ.get("OPENAI_API_KEY")
            refined, read = read_plate_closeup(client, pose, context["pose"], wide, street, plaque, key,
                                              gate_box=context.get("gate"))
            if read is not None:
                for mark in list(read["marks"]):
                    if mark.get("rawLiteral"):
                        continue
                    close = client.image(refined)
                    stable_crop = mark.get("reader") == "ocr" and bool(read.get("cropStage"))
                    unchanged = bool(close and close[1] == read["digest"])
                    agrees = stable_crop
                    if unchanged and not stable_crop:
                        reread = read_focused_plate(close[0], key, monotonic()+45, lambda: None, mark["box"], (),
                                                   enhance=True, normalize=plate_text)
                        agrees = bool(reread and reread["text"] == mark["literal"] and overlaps(mark["box"], reread["box"]))
                    if not unchanged or not agrees:
                        read["marks"].remove(mark)
                        read.pop("unassignedPlate", None)
                        read["focus"].append({"box": mark["box"], "gate": None, "reason": "unreadable"})
                        continue
                    if not mark.get("gate"):
                        gate = restored_owner(wide, context, (close[0], mark["box"]), refined, mark["angle"], lambda _: None,
                                              allow_vision=not stable_crop)
                        mark["gate"] = gate_reference(context["pose"], wide[1], gate) if gate else None
                    if mark["gate"]:
                        read.pop("unassignedPlate", None)
                    mark["requireInnerDoor"] = False
                return {**action, "pose": refined}, read
    return action, read_shot(client, action, street, lambda _: None)


def scan_segment(route, spec, span, state, client, reserve, checkpoint):
    state.setdefault("shots",{})
    selection = shape(spec["polygon"]) if spec.get("polygon") else None
    if not state.get("initialized"):
        setup_segment(route,span,state,client,checkpoint,spec.get("seed"),selection)
    client.reserve = reserve
    target = spec.get("number")
    # Each section spends at most this many distinct views before yielding to the rest of the street.
    view_limit = 36
    def choices():
        last = None
        while len(state["shots"]) < view_limit + 12:
            balance = Counter(s["side"] for s in state["shots"].values())
            seen = set(state["shots"]) | {pose_id(shot["pose"]) for shot in state["shots"].values()}
            offered = {}
            observed = defaultdict(set)
            for shot in state["shots"].values():
                for mark in shot["read"]["marks"]:
                    observed[mark["number"]].add(shot["pose"]["pano"])
            for action in state["queue"]:
                key = pose_id(action["pose"])
                if key in seen:
                    continue
                lead = action.get("leadNumber")
                if lead and action["pose"]["pano"] in observed[lead] and action["mode"] == "tight":
                    continue
                if len(state["shots"]) >= view_limit and (not lead or len(observed[lead])>=3):
                    continue
                prior = offered.get(key)
                if not prior or action["rank"] < prior["rank"]:
                    offered[key]=action
            distances = search_distances(route,target,state["shots"],offered.values())
            def priority(entry):
                lead = entry.get("leadNumber")
                independent = lead and entry["pose"]["pano"] not in observed[lead]
                return (0 if entry["mode"]=="wide" and not balance[entry["side"]] else 1 if independent else entry["rank"]+1,
                        distances.get(pose_id(entry["pose"]),float("inf")),
                        balance[entry["side"]], abs(entry["station"]-spec["anchorStation"]) if "anchorStation" in spec else 0)
            ordered = sorted(offered.values(),key=priority)[:4]
            if not ordered:
                break
            selected = yield {"views":[{"view":i+1,"canEnlarge":False,"mode":a["mode"],
                                "canRevisitPlate":a["mode"]=="revisit","side":a["side"]} for i,a in enumerate(ordered)],
                              "lastView":last}
            action = ordered[selected[0]-1] if selected else ordered[0]
            key = pose_id(action["pose"])
            try:
                with count_vision_dispatches(lambda:reserve("vision")):
                    actual, read = inspect_street_view(client, action, route.street)
            except VisionError:
                # Preserve a transient model failure across a restart. Do not label it an empty street.
                retries = state.setdefault("retries",{})
                retries[key] = retries.get(key,0)+1
                checkpoint()
                if retries[key] < 2:
                    continue
                actual = action
                read = {"state":"vision_failed","marks":[],"focus":[],"gates":[]}
            state["shots"][key] = {**actual,"read":read}
            new = followups(actual,read,list(state["stops"].values()),route)
            if target:
                observed_target = any(m["number"]==target for m in read["marks"])
                if observed_target:
                    for offer in new:
                        offer["rank"] = 1 if offer["mode"]=="tight" else 2
                        offer["targetLead"] = True
                elif not action.get("targetLead"):
                    for offer in new:
                        offer["rank"] += 2
            state["queue"] = [a for a in state["queue"] if pose_id(a["pose"])!=key]
            state["queue"].extend(new)
            last = {"readings":[m["literal"] for m in read["marks"]],"side":action["side"],"mode":action["mode"]}
            checkpoint()
            if target and any(m["number"]==target for m in read["marks"]):
                rows,_ = evaluate(route,span,selection,state,client,with_gates=False)
                if any(r["number"]==target and r["status"]=="paired" for r in rows):
                    break
    drive_scan(choices(),target,monotonic()+1800,os.environ.get("OPENAI_API_KEY"),lambda usage:None,
               before_request=lambda: reserve("agent"))
    doors,gates = evaluate(route,span,selection,state,client,with_gates=True)
    return segment_report(route,span,state,doors,gates)


def segment_report(route, span, state, doors, gates):
    cells = route_cells(route.road,route.junctions,route.coordinate,span)
    seen = set()
    shots = list(state.get("shots",{}).values())
    inspected = [s for s in shots if s["read"]["state"] in ("inspected","partial")]
    for shot in inspected:
        pose = shot["pose"]
        seen.update(camera_cells({**pose,"kind":"perspective","point":route.point(pose)},cells,route.road))
    coverage = [{**{k:v for k,v in cell.items() if k not in ("center","start","end")},
                 "sides":{str(side):"inspected" if (cell["id"],side) in seen else "pending" for side in (1,-1)}} for cell in cells]
    return {"street":route.street,"span":span,"doors":doors,"gates":gates,"coverage":coverage,
            "shots":len(shots),"inspected":len(inspected),"cameras":len(state.get("stops",{})),
            "digests":sorted({s["read"]["digest"] for s in inspected}),
            "sides":{str(side):sum(s["side"]==side for s in inspected) for side in (1,-1)},
            "unreadable":sum(len(s["read"]["focus"]) for s in shots),
            "visionFailed":sum(s["read"]["state"] in ("partial","vision_failed") for s in shots)}


def partial_parts(route,tasks):
    """Account for every checkpoint, including a partially finished section and unreached sections."""
    parts = []
    for task in tasks:
        if task["result"]:
            parts.append(json.loads(task["result"]))
            continue
        work = json.loads(task["work"])
        span = json.loads(task["span"])["span"]
        active = work.get("shots", {})
        if work.get("refocusTargets"):
            active = {k: s for k, s in active.items() if s.get("targetId") in work["refocusTargets"]}
        numbers,_ = gather_observations(route,active)
        observed = [read_row(n, items, "scan_incomplete") for n, items in numbers.items()]
        parts.append(segment_report(route,span,work,work.get("completedDoors", []) + observed,[]))
    return parts

