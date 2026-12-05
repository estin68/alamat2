"""A street-wide, revisioned inventory. Drawn polygons are views onto the same homes."""
from collections import Counter, defaultdict
from copy import deepcopy
from hashlib import sha256
from itertools import combinations
import json
import os
from pathlib import Path
from time import time

from shapely import transform, union_all
from shapely.geometry import LineString, Point, box, mapping, shape

from facade_index import entrance_pair
from frontage_partition import saved_partitions
from google_selection_reader import plate_number
from google_survey_capture import center, image_ray, shifted
from household_numbers import number_rows, suggest_brackets
from map_address_registry import registry_in_area, street_registry_evidence
from map_range import apply_partitions, frontage_junctions, satellite_range
from street_frontage import StreetFrontages
from street_survey import road_position, survey_conflict
from survey_ledger import encode
from survey_plate_context import REJECTED_ACTIONS, frame_key


def street_layout(route, path, survey=None):
    if survey is None:
        survey = satellite_range({"kind": "street"}, route.street)
    apply_partitions(survey, saved_partitions(path, route.street))
    features = survey["geometry"]["features"]
    frontages = StreetFrontages(route, {"range": survey}, {})
    slots, missing = [], []
    shapes = {}
    neighbors = getattr(route, "neighbors", None)
    side_cuts = [frontage_junctions(line, neighbors.geoms if neighbors is not None else ())
                 for line in route.road.geoms]
    for f in features:
        p, geo = f["properties"], shape(f["geometry"])
        if p["kind"] == "missing-imagery":
            missing.append(f["geometry"])
        if p["kind"] not in ("house", "unresolved"):
            continue
        local = transform(geo, route.project, interleaved=False)
        point = local.representative_point()
        line, at, side = road_position(route.road, point)
        branch = list(route.road.geoms).index(line)
        section = sum(cut < at for cut in side_cuts[branch].get(side, ()))
        basis = None
        if p["kind"] == "house":
            basis = ("manual_dividers" if p.get("draftId") else "observed_entrance" if p.get("frontageChecked")
                     else p.get("countBasis"))
        key = sha256(route.street.encode() + geo.normalize().wkb).hexdigest()[:20]
        shapes[key] = local
        slots.append({"slotId": key, "street": route.street, "candidateId": p["id"], "rowId": p["rowId"], "branch": branch,
                      "side": side, "section": section, "station": round(at, 3), "geometry": f["geometry"],
                      "point": route.coordinate(point), "countBasis": basis, "number": None,
                      "status": "pending" if basis else "gap", "reason": "needs_anchors" if basis else "uncounted",
                      "visibility": "not_surveyed", "selectionJobs": [], "photos": [], "attempts": []})
    slots.sort(key=lambda s: (s["branch"], s["side"], s["rowId"], s["section"], s["station"], s["slotId"]))
    missing_shapes = [transform(shape(g), route.project, interleaved=False) for g in missing]
    groups = defaultdict(list)
    for s in slots:
        group = groups[s["branch"], s["side"], s["rowId"], s["section"]]
        if group:
            previous = group[-1]
            # An unobserved separation between two roofs can hide an entire dwelling.
            if shapes[previous["slotId"]].distance(shapes[s["slotId"]]) > 1 or s["station"] <= previous["station"]:
                s["breakBefore"] = True
            elif missing_shapes:
                across = LineString([shapes[previous["slotId"]].representative_point(), shapes[s["slotId"]].representative_point()])
                if any(across.relate_pattern(gap, "T********") for gap in missing_shapes):
                    s["breakBefore"] = True
        group.append(s)
    for row in groups.values():
        order = 0
        for s in row:
            if s["countBasis"]:
                order += 1
                s["order"] = order
    return slots, shapes, frontages, missing, survey["satelliteScan"]["coverage"]


def sightline_outlines(store, route, slots, shapes):
    """Include opaque roofs, unresolved frontages and uncaptured areas on adjoining streets."""
    x1, y1, x2, y2 = route.road.buffer(55).bounds
    west = route.coordinate(Point(x1, y1))
    east = route.coordinate(Point(x2, y2))
    extent = box(west["lng"], west["lat"], east["lng"], east["lat"])
    district = satellite_range({"kind": "area"}, None)
    district["geometry"]["features"] = [f for f in district["geometry"]["features"]
                                        if f["properties"]["kind"] in ("house", "unresolved", "missing-imagery")
                                        and extent.intersects(shape(f["geometry"]))]
    drafts = [draft for draft in saved_partitions(Path(store.namespace)) if extent.intersects(shape(draft["outline"]))]
    apply_partitions(district, drafts)
    own = {s["candidateId"]: s for s in slots}
    obstacles, roofs = [], list(shapes.values())
    for feature in district["geometry"]["features"]:
        props = feature["properties"]
        if props["kind"] not in ("house", "unresolved", "missing-imagery"):
            continue
        slot = own.get(props.get("id"))
        if slot and shape(slot["geometry"]).equals(shape(feature["geometry"])):
            continue
        outline = transform(shape(feature["geometry"]), route.project, interleaved=False)
        obstacles.append(outline)
        if props["kind"] != "missing-imagery":
            roofs.append(outline)
    if route.roofs:
        # Mapped building outlines can cover the same counted terrace. Only the part
        # not already accounted for by the frontage polygons adds a new obstruction.
        covered = union_all(roofs)
        obstacles.extend(roof.difference(covered) for roof in route.roofs)
    return {**shapes, None: union_all(obstacles)}


def attach_evidence(store, db, route, slots, shapes, frontages, records):
    from google_survey_jobs import captured_photos

    by_id = {s["candidateId"]: s for s in slots}
    evidence_by_slot = defaultdict(list)
    photographed_selections = []
    operator_reviews = []
    by_photo, by_frame = {}, defaultdict(dict)
    attempts_by_frame, feedback_by_frame = defaultdict(list), {}
    sightings = defaultdict(dict)
    leads = defaultdict(dict)
    corrections = defaultdict(dict)
    doorway_checks = []
    job_areas = {}
    disputed, operator_checked = defaultdict(dict), defaultdict(dict)
    unavailable_proofs = set()
    audited = {row["frame"]: json.loads(row["data"]) for row in db.execute(
        "SELECT frame,data FROM survey_plate_contexts WHERE namespace=? AND street=?", (store.namespace,route.street))}
    rejected, unseen = set(), set()
    def owner(point):
        covered = [s for s in slots if shapes[s["slotId"]].distance(point) < .02]
        if len(covered) == 1 and covered[0]["countBasis"]:
            return covered[0]
        if covered:
            return None
        slot = by_id.get(frontages.owner(point))
        return slot if slot and slot["countBasis"] else None

    jobs = db.execute("""SELECT id,spec,result,updated FROM jobs WHERE namespace=? AND
        json_extract(spec,'$.street')=? AND coalesce(json_extract(spec,'$.cold'),0)=0 ORDER BY rowid""",
                      (store.namespace, route.street)).fetchall()
    for job in jobs:
        job_id = job["id"]
        spec = json.loads(job["spec"])
        if spec.get("kind") == "selection" and spec.get("polygon"):
            selection = shape(spec["polygon"])
            job_areas[job_id] = spec["polygon"]
            for slot in slots:
                if in_selection(slot, selection):
                    slot["selectionJobs"].append(job_id)
        photos, refs = captured_photos(store, job_id, records=records)
        if photos and spec.get("kind") == "selection":
            photographed_selections.append((job_id, sum(p["viewRole"] != "review" for p in photos)))
        for photo in photos:
            ref = refs[photo["id"]]
            action = photo["feedback"]["action"]
            review = photo.get("reviewFeedbackPhoto") or photo.get("reviewPhoto")
            if review and not photo.get("reviewFeedbackPhoto") and (photo["readings"] or photo["candidateReadings"]) and not (
                    review["readings"] or review["candidateReadings"]):
                review = None
            link = {"jobId": job_id, "photoId": photo["id"], "href": photo["href"], "index": photo["index"],
                    "feedbackHref": (review or photo)["href"] + "#photo-review",
                    "source": photo.get("readingSource"), "pano": ref["pose"]["pano"]}
            frame = frame_key(ref)
            position = ref["pose"].get("point") or {}
            camera = (position.get("lng"), position.get("lat"))
            by_photo[job_id, photo["id"]] = (link, photo["feedback"], frame, camera)
            frame_location = (frame, camera)
            if action in ("correct", "missed", "unreadable", "streetview_missing"):
                previous = feedback_by_frame.get(frame_location)
                if previous is None or previous[0]["revision"] < photo["feedback"]["revision"]:
                    feedback_by_frame[frame_location] = (photo["feedback"], photo["href"])
            if None not in camera:
                by_frame[frame].setdefault(camera, link)
            if action == "correct" and spec.get("kind") == "selection":
                literal = photo["feedback"].get("literal")
                confirmed = plate_number(literal, route.street)
                if confirmed:
                    operator_reviews.append((photo["feedback"]["revision"], frame, {
                        "id": f"survey-photo/{job_id}/{photo['id']}", "street": route.street, "houseNumber": confirmed[0],
                        "plateText": literal, "jobId": job_id, "photoId": photo["id"], "reviewHref": link["href"],
                        "selectionGeometry": spec.get("polygon")}))
            if action in REJECTED_ACTIONS:
                rejected.add(frame)
                if action != "missed":
                    unseen.add(frame)
            target = by_id.get(ref.get("candidateId"))
            if (target and (not ref.get("slotId") or ref["slotId"] == target["slotId"])
                    and ref.get("aim") and shapes[target["slotId"]].distance(route.point({"point": ref["aim"]})) <= 1):
                visibility = ("streetview_missing" if action == "streetview_missing" else
                              "unreadable" if action == "unreadable" else
                              "unassigned" if photo["readings"] or photo["candidateReadings"] else
                              "service_failed" if ref["read"].get("state") == "vision_failed" else
                              "unreadable" if photo.get("doorVisible") else "entrance_unseen")
                attempt = {**link, "visibility": visibility, "role": photo.get("viewRole"),
                           "doorVisible": photo.get("doorVisible"), "readings": photo["readings"] or photo["candidateReadings"]}
                target["attempts"].append(attempt)
                attempts_by_frame[frame_location].append(attempt)
                detail = ref["read"].get("detail") or {}
                bounds = detail.get("inscription")
                if (action not in REJECTED_ACTIONS and None not in camera and bounds
                        and detail.get("visibility") == "complete" and not photo["readings"]):
                    origin = route.point(ref["pose"])
                    heading, _ = image_ray(ref["pose"], *center(bounds))
                    ray = LineString([origin, shifted(origin, heading, 40)])
                    inside = ray.intersection(shapes[target["slotId"]])
                    size = bounds[2] - bounds[0]
                    if inside.geom_type in ("LineString", "MultiLineString") and inside.length > 1 and size > target.get("plaqueTarget", {}).get("width", 0):
                        target["plaqueTarget"] = {"point": route.coordinate(inside.interpolate(.35, normalized=True)),
                                                 "width": size, "pano": link["pano"]}
            read = ref["read"]
            if action == "missed" and spec.get("doorFirst") and None not in camera and not (read.get("detail") or {}).get("relocated"):
                marks = read.get("marks", [])
                number = plate_number(photo["feedback"].get("literal"), route.street)
                if (number and len(marks) == 1 and marks[0].get("displayPoint") and marks[0].get("box")
                        and route.road.distance(route.point(ref["pose"])) <= 10):
                    nearby = owner(route.point({"point": marks[0]["displayPoint"]}))
                    if nearby:
                        corrections[nearby["slotId"]][frame, number[0]] = {"pose": ref["pose"], "bounds": marks[0]["box"]}
            if photo["viewRole"] == "review" or action in REJECTED_ACTIONS or not spec.get("doorFirst") or None in camera:
                continue
            for m in read.get("marks", []):
                if not m.get("angle") or not m.get("number") or m.get("rawLiteral"):
                    continue
                pose = ref["pose"]
                if route.road.distance(route.point(pose)) > 10:
                    continue
                context = read.get("contextDoor") or ({"pose": pose, "digest": ref["digest"], "bounds": read["door"]} if read.get("door") else None)
                owned = bool(context and m.get("gate") and not read.get("unassignedPlate"))
                check = audited.get(frame)
                # A negative review of a different download says nothing about the archived pixels.
                if check and check["status"] in ("frame_changed", "changed_unassigned"):
                    check = None
                if check and (check["status"] != "owned" or check.get("literal") != m["literal"]
                              or check.get("plateDigest", ref["digest"]) != ref["digest"]):
                    continue
                point = m.get("displayPoint")
                if point and not (read.get("detail") or {}).get("relocated"):
                    nearby = owner(route.point({"point": point}))
                    if nearby:
                        leads[nearby["slotId"]][frame] = {
                            "number": m["number"], "point": point, "photo": link,
                            "view": {"pose": pose, "bounds": m["box"]} if m.get("box") else None}
                if check:
                    context, owned = check["door"], True
                wall = audited.get("doorway/" + frame)
                if wall and wall["status"] == "owned" and wall["literal"] == m["literal"] and wall["plateDigest"] == ref["digest"]:
                    doorway_checks.append((wall, pose, m["number"], link))
                shot = {"point": route.point(pose), "pano": link["pano"], "heading": m["angle"][0],
                        "digest": ref["digest"], "link": link, "frame": frame, "door": context if owned else None,
                        "plate": {"pose": pose, "bounds": m["box"]} if m.get("box") else None,
                        "gate": m.get("gate"), "check": check}
                sightings[m["number"], m["literal"]][frame] = shot
        report = json.loads(job["result"] or "{}").get("report", {})
        for row in report.get("doors", []):
            if survey_conflict(row) and (xy := row.get("point") or row.get("displayPoint")):
                slot = owner(route.point({"point": xy}))
                if slot:
                    conflicts = disputed[slot["slotId"]]
                    number = row.get("number")
                    conflicts[number] = max(job["updated"], conflicts.get(number, 0))
        for task in store.tasks(job_id):
            span, work = json.loads(task["span"]), json.loads(task["work"])
            if not isinstance(span, dict) or not work.get("initialized"):
                continue
            failed = {shot.get("candidateId"): shot.get("read", {}).get("state")
                      for shot in work.get("shots", {}).values() if not shot.get("read", {}).get("digest")}
            scheduled = {t.get("candidateId") for t in work.get("targets", [])}
            for aim in span.get("frontageAims", []):
                target = by_id.get(aim["candidateId"])
                if (not target or aim["candidateId"] in work.get("reusedTargets", [])
                        or aim.get("slotId", target["slotId"]) != target["slotId"]):
                    continue
                if not aim.get("slotId") and aim.get("point") and shapes[target["slotId"]].distance(route.point(aim)) > 1:
                    continue
                if not target["attempts"] and (aim["candidateId"] not in scheduled or aim["candidateId"] in failed):
                    target["visibility"] = "service_failed" if failed.get(aim["candidateId"]) == "vision_failed" else "no_coverage"

    def capture_links(captures, pano):
        links = []
        for capture in captures:
            pose = capture.get("pose") or {}
            if pose.get("pano") != pano or not capture.get("digest") or not all(k in pose for k in ("heading", "pitch", "fov")):
                return []
            frame = frame_key(capture)
            position = pose.get("point") or {}
            link = by_frame[frame].get((position.get("lng"), position.get("lat")))
            if frame in rejected or not link:
                return []
            if link not in links:
                links.append(link)
        return links

    def audited_wide(check, pano):
        photo = by_photo.get((check.get("wideJob"), check.get("widePhotoId")))
        wide = {**check["door"], "digest": check.get("wideDigest")}
        position = wide["pose"].get("point") or {}
        if photo and capture_links([wide], pano) and photo[2:] == (frame_key(wide), (position.get("lng"), position.get("lat"))):
            return photo[0]

    for rec in records:
        if rec.get("surveyStreet", rec["street"]) != route.street:
            continue
        slot = owner(route.point({"point": rec["entrance"]}))
        if not slot:
            continue
        proof = rec.get("surveyProof") or {}
        links = []
        if proof.get("method") == "operator_photo_feedback":
            photo = by_photo.get((proof.get("jobId"), proof.get("photoId")))
            if photo and photo[1]["action"] == "correct" and photo[2] not in rejected:
                confirmed = plate_number(photo[1].get("literal") or proof.get("literal"), route.street)
                if confirmed and confirmed[0] == rec["houseNumber"]:
                    operator_checked[slot["slotId"]][rec["houseNumber"]] = photo[1].get("reviewedAt") or 0
                    links = [photo[0]]
        elif proof.get("method") == "google_independent_views":
            panos = set()
            for evidence in proof.get("evidence", []):
                plate = evidence.get("plate") or {}
                pano = (plate.get("pose") or {}).get("pano")
                captures = [plate, *(evidence[k] for k in ("innerDoor", "gate") if evidence.get(k))]
                supporting = capture_links(captures, pano)
                if not supporting:
                    links = []
                    break
                panos.add(pano)
                links.extend(link for link in supporting if link not in links)
            if len(panos) < 2:
                links = []
        if links:
            evidence_by_slot[slot["slotId"]].append((rec["houseNumber"], links, proof["method"]))
        else:
            # A recorded address with unavailable evidence must not be overwritten by interpolation.
            unavailable_proofs.add(slot["slotId"])

    visible = sightline_outlines(store, route, slots, shapes) if doorway_checks or leads or corrections or any(
        shot["door"] for shots in sightings.values() for shot in shots.values()) else shapes
    for slot_id, clues in leads.items():
        for frame, lead in list(clues.items()):
            view = lead.pop("view")
            if not view or any(view_house(view, visible, route, fraction) != slot_id for fraction in (.25, .5, .75)):
                del clues[frame]
    for (number, _), shots in sightings.items():
        usable = []
        for shot in shots.values():
            if not shot["door"] or shot["frame"] in rejected:
                continue
            if shot["check"]:
                wide = audited_wide(shot["check"], shot["pano"])
                supporting = [wide] if wide else []
            else:
                captures = [shot["door"]]
                if isinstance(shot["gate"], dict):
                    captures.append(shot["gate"])
                supporting = capture_links(captures, shot["pano"])
            if supporting:
                shot["supporting"] = supporting
                usable.append(shot)
        for a, b in combinations(usable, 2):
            point = entrance_pair(a, b, route.road, route.roofs, allow_uncertain_outline=True)
            if point is None:
                continue
            slot = owner(point)
            if not slot:
                # A plate on a shared wall cannot locate the home. Independently triangulate
                # the two observed house doors, then check the plate against that frontage.
                door_rays = [{**v, "heading":image_ray(v["door"]["pose"], *center(v["door"]["bounds"]))[0]} for v in (a,b)]
                door_point = entrance_pair(*door_rays, route.road, [], allow_uncertain_outline=True)
                match = owner(door_point) if door_point is not None else None
                if match:
                    line, side, low, high, _, outline = frontages.cells[match["candidateId"]]
                    plate_line, at, plate_side = road_position(route.road, point)
                    if line.equals(plate_line) and side == plate_side and low - 1 <= at <= high + 1 and outline.distance(point) <= 9:
                        slot = match
            if not slot or not all(door_faces_slot(view["door"], slot, visible, route) for view in (a, b)):
                continue
            if any(not clear_plate_path(view, point, slot["slotId"], visible) for view in (a, b)):
                continue
            links = [a["link"], b["link"]]
            for view in (a, b):
                links.extend(link for link in view["supporting"] if link not in links)
            evidence_by_slot[slot["slotId"]].append((number, links, "paired_frontage"))
    unlocated = {}
    for wall, pose, number, link in doorway_checks:
        wide = audited_wide(wall, link["pano"])
        plate_frame = frame_key({"pose": pose, "digest": wall["plateDigest"]})
        if not wide or wall["door"]["pose"]["fov"] <= pose["fov"] or plate_frame in rejected:
            continue
        plate = {"pose": pose, "bounds": wall["plateBox"]}
        # The number and the actual door must independently project inside the same counted home.
        # This associates a number to a footprint. One camera cannot measure an entrance coordinate.
        hits = {view_house(view, visible, route, fraction) for view in (wall["door"], plate) for fraction in (.25, .5, .75)}
        if len(hits) == 1 and None not in hits:
            slot = next(s for s in slots if s["slotId"] in hits)
            if slot["countBasis"] and all(p["number"] == number for frame, p in leads[slot["slotId"]].items() if frame not in rejected):
                evidence_by_slot[slot["slotId"]].append((number, [wide, link], "doorway_wall_photo"))
                continue
        identity = (number, wall["wideJob"], wall["widePhotoId"], link["photoId"])
        heading, _ = image_ray(pose, *center(wall["plateBox"]))
        origin = route.point(pose)
        sightline = [route.coordinate(shifted(origin, heading, meters)) for meters in (4, 30)]
        unlocated[identity] = {"street": route.street, "number": number, "literal": wall["literal"], "reason": "frontage_uncertain",
                               "photos": [{**wide, "viewRole": "wide"}, {**link, "viewRole": "detail"}],
                               "selectionGeometry": job_areas.get(wall["wideJob"]),
                               "sightline": mapping(LineString([(p["lng"], p["lat"]) for p in sightline]))}
    # A corrected literal applies to these exact pixels, including copies in older batches.
    for key, (feedback, href) in feedback_by_frame.items():
        for attempt in attempts_by_frame.get(key, []):
            action = feedback["action"]
            if action in ("correct", "missed") and not feedback.get("literal"):
                continue
            readings = [feedback["literal"]] if action in ("correct", "missed") else []
            attempt.update(readings=readings, source="operator", feedbackHref=href + "#photo-review",
                           visibility="unassigned" if readings else action)
    by_slot = {s["slotId"]: s for s in slots}
    for note in db.execute("""SELECT * FROM survey_household_observations WHERE namespace=? AND street=?
            ORDER BY observed_on DESC,rowid DESC""", (store.namespace, route.street)):
        slot = by_slot.get(note["slot"])
        if not slot or note["job"] not in slot["selectionJobs"]:
            continue
        pictures = []
        for saved in json.loads(note["photos"]):
            evidence = by_photo.get((note["job"], saved["id"]))
            if evidence:
                pictures.append({**evidence[0], "label": saved["label"], "digest": saved["digest"]})
        slot.setdefault("captureNotes", []).append({"date": note["observed_on"], "label": note["label"],
            "text": note["observation"], "reportPath": note["source"], "photos": pictures})
    for slot in slots:
        # Repeated downloads of one panorama do not add independent endpoint photos.
        slot_leads = list({(lead["number"], lead["photo"]["pano"]): lead for frame, lead in leads[slot["slotId"]].items()
                           if frame not in rejected}.values())
        if slot_leads:
            slot["plateLeads"] = slot_leads
        # A typed correction can challenge an inferred number at the original sign's
        # approximate location. The operator has not independently located a house door.
        corrected = {n for (frame, n), view in corrections[slot["slotId"]].items()
                     if frame not in unseen and door_faces_slot(view, slot, visible, route)}
        if corrected:
            slot["reviewedNumbers"] = sorted(corrected | set(slot.get("reviewedNumbers", [])))
        claims = evidence_by_slot[slot["slotId"]]
        if slot["attempts"]:
            observed = {a["visibility"] for a in slot["attempts"]}
            slot["visibility"] = next(v for v in ("streetview_missing", "unassigned", "unreadable", "entrance_unseen", "service_failed") if v in observed)
        numbers = {n for n, _, _ in claims}
        if (slot["slotId"] in unavailable_proofs or len(numbers) > 1 or any(
                operator_checked[slot["slotId"]].get(n, 0) <= when for n, when in disputed[slot["slotId"]].items())):
            slot.update(status="conflict", reason="competing_evidence")
        elif claims:
            number, links, method = claims[0]
            slot.update(status="verified", reason=method, number=number, photos=links, visibility="read")
    active_reviews = [review for _, frame, review in sorted(operator_reviews, key=lambda item: item[0], reverse=True)
                      if frame not in rejected]
    return photographed_selections, active_reviews, list(unlocated.values())


def door_faces_slot(door, slot, shapes, route):
    return all(view_house(door, shapes, route, f) == slot["slotId"] for f in (.25, .5, .75))


def clear_plate_path(shot, point, slot_id, outlines):
    plate = shot["plate"]
    if not plate:
        return False
    left, top, right, bottom = plate["bounds"]
    camera = shot["point"]
    distance = camera.distance(point)
    for fraction in (.25, .5, .75):
        heading, _ = image_ray(plate["pose"], left + fraction * (right - left), (top + bottom) / 2)
        ray = LineString([camera, shifted(camera, heading, distance)])
        if any(key != slot_id and ray.relate_pattern(outline, "T********") for key, outline in outlines.items()):
            return False
    return True


def view_house(door, shapes, route, fraction):
    camera = route.point(door["pose"])
    l, t, r, b = door["bounds"]
    heading, _ = image_ray(door["pose"], l + fraction * (r - l), (t + b) / 2)
    ray = LineString([camera, shifted(camera, heading, 35)])
    hits = sorted(((camera.distance(hit), key) for key, outline in shapes.items()
                   if not (hit := ray.intersection(outline)).is_empty), key=lambda entry: entry[0])
    if hits and (len(hits) == 1 or hits[1][0] > hits[0][0] + 1):
        return hits[0][1]


def totals(slots):
    counts = Counter(s["status"] for s in slots)
    return {**{k: counts[k] for k in ("verified", "inferred", "pending", "conflict", "gap")},
            "counted": sum(bool(s["countBasis"]) for s in slots)}


def in_selection(slot, area):
    if slot["countBasis"]:
        return area.covers(Point(slot["point"]["lng"], slot["point"]["lat"]))
    return area.intersects(shape(slot["geometry"]))


def reviewed_in_area(registry, operator_reviews, area=None):
    evidence = registry_in_area(registry, area)
    reviews = list(evidence["reviewedPlates"])
    numbers = {p["houseNumber"] for p in [*evidence["registeredEntrances"], *reviews]}
    for review in operator_reviews:
        if review["houseNumber"] in numbers:
            continue
        scope = review["selectionGeometry"]
        if area is not None and (not scope or not area.covers(shape(scope))):
            continue
        reviews.append(review)
        numbers.add(review["houseNumber"])
    return {**evidence, "reviewedPlates": reviews}


def household_report(store, route, area=None):
    survey = satellite_range({"kind": "street"}, route.street)
    with store.write() as db:
        # Feedback promotions also take this lock before updating the address registry.
        # Read their pins and feedback together before appending the next street revision.
        registry = street_registry_evidence(Path(store.namespace), route.street)
        slots, shapes, frontages, missing, coverage = street_layout(route, Path(store.namespace), survey)
        candidates = {s["candidateId"]: s for s in slots if s["countBasis"]}
        for plate in registry["reviewedPlates"]:
            position = plate.get("frontageEstimate", {}).get("point")
            slot = candidates.get(frontages.owner(route.point({"point": position}))) if position else None
            if slot:
                # A frontage estimate supplies a clue, while located evidence can verify a house.
                slot.setdefault("reviewedNumbers", []).append(plate["houseNumber"])
        jobs, operator_reviews, unlocated = attach_evidence(store, db, route, slots, shapes, frontages, registry["registeredEntrances"])
        number_rows(slots)
        suggest_brackets(slots)
        data = {"street": route.street, "households": slots, "missingImagery": missing, "satelliteCoverage": coverage,
                "unlocatedReadings": unlocated, **reviewed_in_area(registry, operator_reviews)}
        raw = encode(data)
        digest = sha256(raw.encode()).hexdigest()
        previous = db.execute("""SELECT revision,digest FROM survey_household_revisions WHERE namespace=? AND street=?
                                 ORDER BY revision DESC LIMIT 1""", (store.namespace, route.street)).fetchone()
        revision = previous["revision"] if previous else 0
        if not previous or digest != previous["digest"]:
            revision += 1
            db.execute("INSERT INTO survey_household_revisions VALUES(?,?,?,?,?,?)",
                       (store.namespace, route.street, revision, digest, raw, time()))
    whole = totals(slots)
    selections = {}
    for job, count in reversed(jobs):
        members = [s for s in slots if s["countBasis"] and job in s["selectionJobs"]]
        if not members:
            continue
        key = tuple(s["slotId"] for s in members)
        if key not in selections:
            selections[key] = {"jobId":job, "photos":count, "households":len(members),
                               "point": {"lng":sum(s["point"]["lng"] for s in members)/len(members),
                                         "lat":sum(s["point"]["lat"] for s in members)/len(members)}}
    complete = bool(whole["counted"] and {s["side"] for s in slots if s["countBasis"]} == {-1, 1}
                    and not missing and not any(whole[k] for k in ("pending", "gap", "conflict")))
    if area is not None:
        slots = [s for s in slots if in_selection(s, area)]
        missing = [g for g in missing if area.intersects(shape(g))]
        unlocated = [entry for entry in unlocated if entry["selectionGeometry"]
                     and area.intersection(shape(entry["selectionGeometry"])).intersects(shape(entry["sightline"]))]
    port = int(os.environ.get("ALAMAT_ADDRESS_PORT", "8101"))
    for slot in slots:
        slot["recordHref"] = f"http://127.0.0.1:{port}/alamat/survey-household/{slot['slotId']}.html"
        slot["needsCapture"] = bool(slot["countBasis"] and not has_survey_record(slot))
    return {**data, **reviewed_in_area(registry, operator_reviews, area), "households": slots, "missingImagery": missing, "counts": totals(slots),
            "unlocatedReadings": unlocated, "streetCounts": whole, "streetComplete": complete,
            "streetBatches": list(selections.values()), "revision": revision}


def blind_check(slots):
    """Keep only the independently measured geometry and the two unmasked endpoint reads."""
    groups = defaultdict(list)
    for s in slots:
        groups[s.get("street"), s["rowId"], s["side"], s["branch"], s["section"]].append(s)
    metrics = []
    for count in (1, 2):
        tested = set()
        attempted = correct = 0
        errors = []
        for row in groups.values():
            row = sorted(row, key=lambda s: s["station"])
            for i in range(len(row) - count - 1):
                window = row[i:i + count + 2]
                if any(s["status"] != "verified" for s in window) or any(s.get("breakBefore") for s in window[1:]):
                    continue
                if any(s["slotId"] in tested for s in window[1:-1]):
                    continue
                masked = [{k: deepcopy(s[k]) for k in ("rowId","slotId","side","branch","section","station","countBasis")}
                          for s in window]
                for j, s in enumerate(masked):
                    endpoint = j in (0, len(masked)-1)
                    s.update(status="verified" if endpoint else "pending", number=window[j]["number"] if endpoint else None, photos=[])
                number_rows(masked)
                for output, truth in zip(masked[1:-1], window[1:-1], strict=True):
                    tested.add(truth["slotId"])
                    if output["status"] == "inferred":
                        attempted += 1
                        if output["number"] == truth["number"]:
                            correct += 1
                        else:
                            errors.append({"slotId": truth["slotId"], "expected": truth["number"], "actual": output["number"]})
        metrics.append({"hidden": count, "eligible": len(tested), "predicted": attempted, "correct": correct, "errors": errors})
    return metrics


def anchor_targets(slots):
    """Seek anchors among unsurveyed homes. Wide and detail shots share the first investigation."""
    rows = defaultdict(list)
    for s in slots:
        rows[s["rowId"], s["branch"], s["side"], s["section"]].append(s)
    targets = set()
    def select(run):
        if not run:
            return
        choices = [s for s in run if not has_survey_record(s)]
        if not choices:
            return
        targets.update(s["candidateId"] for s in choices if s.get("reviewedNumbers") or s.get("plateLeads"))
        targets.update(s["candidateId"] for s in (choices[0], choices[-1]))
        middle = (run[0]["station"] + run[-1]["station"]) / 2
        if len(choices) > 2:
            targets.add(min(choices, key=lambda s: abs(s["station"] - middle))["candidateId"])
    for row in rows.values():
        run = []
        for s in sorted(row, key=lambda s: s["station"]):
            if s.get("breakBefore") or s["status"] in ("verified","inferred","gap"):
                select(run)
                run = []
            if s["status"] in ("pending","conflict"):
                run.append(s)
        select(run)
    return targets


def has_survey_record(slot):
    return bool(slot.get("attempts") or slot.get("captureNotes") or slot.get("number")
                or slot.get("visibility") in ("no_coverage", "streetview_missing"))
