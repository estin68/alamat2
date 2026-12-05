"""Revisit archived plate reads from two actual panoramas using their original wide frames."""
from collections import defaultdict
from contextlib import closing
from hashlib import sha256
from itertools import combinations
import json
import os
from pathlib import Path
from time import monotonic

from shapely.geometry import Point, shape

from facade_index import entrance_pair
from facade_transcription import BOX_SCHEMA, valid_box
from google_selection_reader import focused_ocr, frame_result, plate_number, plate_text, reproject_plaque
from google_survey_capture import SIZE, gate_pixels, pose_id
from house_number_vision import RESCUE_MODEL, VisionError, ask_vision, count_vision_dispatches, image_input, object_schema
from map_address_registry import list_map_addresses
from survey_ledger import encode


REJECTED_ACTIONS = frozenset(("missed", "unreadable", "streetview_missing"))


def frame_key(ref):
    return sha256(encode([pose_id(ref["pose"]), ref["digest"]]).encode()).hexdigest()


def changed_view_key(obs, plate_digest, wide_digest, doorway_wall):
    frames = [frame_key({**obs["ref"], "digest": plate_digest}), frame_key({**obs["wide"], "digest": wide_digest})]
    return "changed/" + sha256(encode([*frames, obs["literal"], obs["box"], doorway_wall]).encode()).hexdigest()


def check_view(key, client, street, obs, reserve, *, fresh=False, doorway_wall=False, checked=()):
    ref, wide = obs["ref"], obs["wide"]
    if ref["pose"]["pano"] != wide["pose"]["pano"]:
        return {"status": "out_of_frame"}
    close_frame = client.image(ref["pose"])
    whole_frame = close_frame if pose_id(ref["pose"]) == pose_id(wide["pose"]) else client.image(wide["pose"])
    if not close_frame or not whole_frame:
        return None
    changed = close_frame[1] != ref["digest"] or whole_frame[1] != wide["digest"]
    if changed and not fresh:
        return {"status": "frame_changed"}
    if changed and changed_view_key(obs, close_frame[1], whole_frame[1], doorway_wall) in checked:
        return None
    bounds = obs["box"]
    frame_box = reproject_plaque(bounds, ref["pose"], wide["pose"])
    if not frame_box:
        return {"status": "out_of_frame"}
    normalized = [round(v * 1000 / SIZE) for v in frame_box]
    prompt = (f"The first photo shows the frontage. The second is the same panorama aimed at the sign. "
              f"The third enlarges that sign. Its approximate box in the FIRST frame is {normalized} "
              "on a 0–1000 grid. Transcribe every visible character of the fixed house number, including "
              "letters or slashes. Null for a partial, unreadable or movable number. Trace the sign "
              "through its own driveway or gatepost to the actual house entrance door under the porch. "
              "Return the bounding box of that pedestrian door in the FIRST frame ONLY if the connection "
              "is visible and unambiguous. A shared boundary pillar by itself cannot settle ownership. "
              "Never return a car gate, garage opening or a neighboring unit's door. "
              "Give plateBox for the complete sign in the SECOND frame. "
              "Use [left,top,right,bottom] on a 0–1000 grid. Prefer null to guessing.")
    if doorway_wall:
        prompt += (" Report 'doorway' only if the inscription is attached to the actual house door, "
                   "its frame, or the same continuous facade wall directly beside that door. Ground your "
                   "doorBox in the wide image and verify the same relationship in the detail. "
                   "Use 'other' for any gatepost, boundary wall, freestanding object, or uncertain relationship.")
    x, y, r, b = bounds
    margin = max(4, b-y)
    with close_frame[0].crop((max(0,x-margin), max(0,y-margin), min(SIZE,r+margin), min(SIZE,b+margin))) as crop:
        with crop.resize((max(1,crop.width*4), max(1,crop.height*4))) as enlarged:
            content = [{"type":"input_text","text":prompt},
                       *(image_input(im, SIZE, model=RESCUE_MODEL, lossless=True)
                         for im in (whole_frame[0], close_frame[0], enlarged))]
    box_field = {"anyOf":[BOX_SCHEMA,{"type":"null"}]}
    fields = {"literal":{"type":["string","null"]},"doorBox":box_field,"plateBox":box_field}
    if doorway_wall:
        fields["mounting"] = {"type":"string", "enum":["doorway", "other"]}
    schema = object_schema(fields)
    with count_vision_dispatches(lambda: reserve("vision")):
        answer = ask_vision(key, RESCUE_MODEL, "household_plate_and_entrance", schema, content, 480,
                            deadline=monotonic()+40)
    literal = plate_text(answer.get("literal"), street)
    unassigned = {"status": "changed_unassigned" if changed else "unassigned", "literal": literal,
                  "wideDigest": whole_frame[1], "plateDigest": close_frame[1]}
    if (not literal or literal != obs["literal"] or not valid_box(answer.get("doorBox")) or not valid_box(answer.get("plateBox"))
            or (doorway_wall and answer.get("mounting") != "doorway")):
        return unassigned
    plate = gate_pixels(answer["plateBox"])
    if min(plate[2],r) <= max(plate[0],x) or min(plate[3],b) <= max(plate[1],y):
        return unassigned
    return {"status":"owned", "literal":literal, "wideDigest":whole_frame[1], "plateDigest":close_frame[1],
            "plateBox":plate, "frameChanged":changed,
            "door":{"pose":wide["pose"], "bounds":gate_pixels(answer["doorBox"])}}


def bind_current_frames(store, street, obs, reading):
    """Give freshly read pixels their own permanent photograph and camera ray."""
    wide, detail, job = obs["wide"], obs["ref"], obs["wideJob"]
    wide_id = obs["widePhotoId"]
    same_photo = obs["widePhotoId"] == obs["photoId"]
    if reading["wideDigest"] != wide["digest"] and not same_photo:
        wide_read = {"surveyRole":"wide", "reader":"openai", "state":"inspected", "door":reading["door"]["bounds"],
                     "digest":reading["wideDigest"], "marks":[], "gates":[], "focus":[]}
        wide_id = store.save_photo_retake(job, wide_id, wide["pose"], reading["wideDigest"], wide_read)
    if reading["plateDigest"] != detail["digest"]:
        literal = reading["literal"]
        parsed = plate_number(literal, street)
        if not parsed:
            return {}
        read = frame_result(detail["pose"], reading["plateDigest"], None, None, *parsed, literal, reading["plateBox"], "openai")
        read.update(surveyRole="wide" if same_photo else "detail", firstPose=wide["pose"], firstDigest=reading["wideDigest"])
        if same_photo:
            read["door"] = reading["door"]["bounds"]
        detail_id = store.save_photo_retake(job,obs["photoId"],detail["pose"],reading["plateDigest"],read)
        if same_photo:
            wide_id = detail_id
    wide_href = obs["wideHref"].rsplit("/",1)[0] + "/" + wide_id + ".html"
    reading.update(widePhotoId=wide_id,wideHref=wide_href,wideJob=job)
    current = frame_key({**detail, "digest":reading["plateDigest"]})
    previous = frame_key(detail)
    return ({previous:{"status":"replaced","current":current},current:reading} if previous != current
            else {current:reading})


def record_checks(store, street, updates):
    with store.write() as db:
        db.executemany("""INSERT INTO survey_plate_contexts VALUES(?,?,?,?) ON CONFLICT(namespace,street,frame)
            DO UPDATE SET data=excluded.data WHERE json_extract(survey_plate_contexts.data,'$.status')
            IN ('frame_changed','changed_unassigned')""",
            [(store.namespace, street, frame, encode(value)) for frame, value in updates.items()])


def changed_rejection(obs, reading, doorway_wall):
    key = changed_view_key(obs, reading["plateDigest"], reading["wideDigest"], doorway_wall)
    source = ("doorway/" if doorway_wall else "") + frame_key(obs["ref"])
    return {key: {**reading, "status": "unassigned", "sourceFrame": source}}


def original_wide(ref, mark, first_pose, options):
    if pose_id(ref["pose"]) == pose_id(first_pose):
        return options.get(ref["digest"])
    read = ref["read"]
    digest = read.get("firstDigest") or (read.get("unassignedPlate") or {}).get("contextDigest")
    if digest:
        return options.get(digest)
    for context in (read.get("contextDoor"), mark.get("gate")):
        if isinstance(context, dict) and context.get("pose") == first_pose and context.get("digest"):
            return options.get(context["digest"])
    if len(options) == 1:
        return next(iter(options.values()))


def audit_pairs(store, route, spec, client, reserve):
    """Bounded, resumable checks. Only request original pixels for plausible stereo pairs in this polygon."""
    from google_survey_jobs import captured_photos
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        return 0
    area = shape(spec["polygon"])
    records = list_map_addresses({}, Path(store.namespace))["records"]
    confirmed = {r["houseNumber"] for r in records if r.get("surveyStreet", r["street"]) == route.street}
    groups = defaultdict(dict)
    with closing(store.connect()) as db:
        jobs = list(db.execute("""SELECT id,spec FROM jobs WHERE namespace=? AND json_extract(spec,'$.street')=?
                               AND coalesce(json_extract(spec,'$.cold'),0)=0 ORDER BY rowid DESC""", (store.namespace, route.street)))
        history = {frame: json.loads(data) for frame, data in db.execute(
            "SELECT frame,data FROM survey_plate_contexts WHERE namespace=? AND street=?", (store.namespace, route.street))}
    checked = {frame for frame, v in history.items() if v.get("status") not in ("frame_changed", "changed_unassigned")}
    changed_sources = {v["sourceFrame"] for v in history.values() if v.get("sourceFrame")}
    rejected = set()
    for row in jobs:
        archived = json.loads(row["spec"])
        polygon = archived.get("polygon")
        overlaps = archived["kind"] == "selection" and polygon and shape(polygon).intersects(area)
        if not overlaps and not any(p["action"] in REJECTED_ACTIONS for p in store.photo_feedback(row["id"]).values()):
            continue
        photos, refs = captured_photos(store,row["id"],records=records)
        rejected.update(frame_key(refs[p["id"]]) for p in photos if p["feedback"]["action"] in REJECTED_ACTIONS)
        if not overlaps:
            continue
        wide_by_pose = defaultdict(dict)
        for p in photos:
            if p["fov"] >= 40 and (p.get("viewRole") in ("wide", "wide_retry") or
                                  (not p.get("viewRole") and p.get("mode") in ("first", "alternate"))):
                ref = refs[p["id"]]
                wide_by_pose[pose_id(ref["pose"])].setdefault(ref["digest"], (p, ref))
        for photo in photos:
            ref = refs[photo["id"]]
            pose = ref["pose"]
            if photo["viewRole"] == "review" or photo["feedback"]["action"] in REJECTED_ACTIONS:
                continue
            read = ref["read"]
            first_pose = read.get("firstPose") or pose
            wides = wide_by_pose.get(pose_id(first_pose), {})
            for mark in read.get("marks", ()):
                if not mark.get("angle") or not mark.get("box") or mark.get("rawLiteral") or mark.get("number") in confirmed:
                    continue
                wide = original_wide(ref, mark, first_pose, wides)
                if not wide or wide[0]["feedback"]["action"] in REJECTED_ACTIONS:
                    continue
                obs = {"point":route.point(pose), "heading":mark["angle"][0], "pano":pose["pano"], "digest":ref["digest"],
                       "literal":mark["literal"], "box":mark["box"], "ref":ref, "photoId":photo["id"], "wide":wide[1], "wideHref":wide[0]["href"],
                       "widePhotoId":wide[0]["id"], "wideJob":row["id"], "doorVisible":bool(wide[0]["doorVisible"])}
                groups[mark["literal"]].setdefault(frame_key(ref), obs)
    for literal, frames in groups.items():
        groups[literal] = {frame: obs for frame, obs in frames.items() if frame not in rejected and frame_key(obs["wide"]) not in rejected}
    pairs = []
    for literal, candidates in groups.items():
        for (ka,a),(kb,b) in combinations(candidates.items(), 2):
            keys = (ka, kb)
            if all(k in checked for k in keys) or any(k in checked and (
                    history[k].get("status") != "owned" or history[k].get("literal") != literal) for k in keys):
                continue
            point = entrance_pair(a,b,route.road,route.roofs,allow_uncertain_outline=True)
            if point is None or not area.covers(Point(*route.coordinate(point).values())):
                continue
            size = sum((v["box"][2]-v["box"][0])*(v["box"][3]-v["box"][1]) for v in (a,b))
            score = (not any(k in changed_sources for k in keys), sum(k in checked for k in keys),
                     a["doorVisible"] + b["doorVisible"], size)
            pairs.append((score,literal,ka,a,kb,b))
    used = set()
    reviewed = 0
    for _, literal, ka, a, kb, b in sorted(pairs,key=lambda pair:pair[0],reverse=True):
        if literal in used:
            continue
        used.add(literal)
        for k, obs in ((ka,a),(kb,b)):
            if k in checked:
                continue
            try:
                reading = check_view(key, client, route.street, obs, reserve, fresh=True, checked=checked)
            except VisionError:
                continue
            if reading:
                if reading["status"] == "changed_unassigned":
                    updates = changed_rejection(obs, reading, False)
                elif reading.get("frameChanged"):
                    updates = bind_current_frames(store, route.street, obs, reading)
                else:
                    reading.update(wideHref=obs["wideHref"], widePhotoId=obs["widePhotoId"], wideJob=obs["wideJob"])
                    updates = {k:reading}
                if updates:
                    record_checks(store, route.street, updates)
                checked.update(updates)
                reviewed += bool(updates)
        if len(used) >= 2:
            break
    if spec.get("doorRevision", 0) >= 17:
        reviewed += audit_doorway_endpoints(store, route, area, groups, checked, client, reserve, key, changed_sources)
    return reviewed


def audit_doorway_endpoints(store, route, area, groups, checked, client, reserve, key, changed_sources=()):
    """Verify a fixed number on the inner doorway independently of the proposed sequence."""
    from survey_households import household_report
    report = household_report(store, route, area)
    wanted = defaultdict(set)
    for slot in report["households"]:
        for anchor in (slot.get("suggestion") or {}).get("anchors", []):
            if not anchor["verified"]:
                wanted[anchor["number"]].update(p["pano"] for p in anchor["photos"])
    candidates = []
    for literal, frames in groups.items():
        parsed = plate_number(literal, route.street)
        if not parsed or parsed[0] not in wanted:
            continue
        eligible = [(f, obs) for f, obs in frames.items()
                    if "doorway/" + f not in checked and obs["ref"]["read"].get("reader") == "ocr"
                    and obs["pano"] in wanted[parsed[0]]
                    and obs["ref"]["pose"]["fov"] < obs["wide"]["pose"]["fov"] and obs["doorVisible"]]
        if not eligible:
            continue
        ranked = [(("doorway/" + f not in changed_sources, obs["box"][2] - obs["box"][0]), f, obs) for f, obs in eligible]
        score, original, obs = max(ranked, key=lambda item: item[0])
        candidates.append((score, original, obs, literal))
    reviewed = 0
    for _, original, obs, literal in sorted(candidates, key=lambda item: item[0], reverse=True)[:2]:
        try:
            reading = check_view(key, client, route.street, obs, reserve, fresh=True, doorway_wall=True, checked=checked)
        except VisionError:
            continue
        if not reading or reading["status"] == "frame_changed":
            continue
        if reading.get("frameChanged") and reading["plateDigest"] != obs["ref"]["digest"]:
            current = client.image(obs["ref"]["pose"])
            if not current or current[1] != reading["plateDigest"]:
                continue
            second = focused_ocr(current[0], reading["plateBox"], route.street, inscription=True)
            if not second or second[0] != literal:
                reading["status"] = "changed_unassigned"
        if reading["status"] == "changed_unassigned":
            updates = changed_rejection(obs, reading, True)
        elif reading.get("frameChanged"):
            fresh = bind_current_frames(store, route.street, obs, reading)
            updates = {"doorway/" + frame: value for frame, value in fresh.items()}
        else:
            reading.update(wideJob=obs["wideJob"], widePhotoId=obs["widePhotoId"])
            updates = {"doorway/" + original: reading}
        if updates:
            record_checks(store, route.street, updates)
            checked.update(updates)
            reviewed += 1
    return reviewed
