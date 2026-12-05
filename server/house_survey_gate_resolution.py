"""Identify two neighboring entrances from the street before reading either house number."""

import re
from dataclasses import dataclass
from math import cos, radians, sin

from shapely.geometry import LineString, shape

from house_number_vision import object_schema
from house_survey import endpoints, opening_record
from house_survey_camera import project_box, reframe
from house_survey_geometry import SurveyGeometry, image_box
from house_survey_google import (BOX, SurveyError, agreed_street_marking, compare_literal, nullable, plate_literal,
                                 readable_prefix)
from house_survey_prediction import same_row
from house_survey_store import parsed
from street_view_geometry import SIZE, angular_gap, image_ray


OBSERVATION = object_schema({"frame": {"type": "integer"}, "gate": BOX})
MEMBER = object_schema({"order": {"type": "integer"}, "cue": {"type": "string"},
                        "observations": {"type": "array", "items": OBSERVATION}})
GATE_PAIR_SCHEMA = object_schema({
    "distinctAdjacentEntrances": {"type": "boolean"}, "explanation": {"type": "string"},
    "members": {"type": "array", "items": MEMBER},
})
FIXED_SIGN_SCHEMA = object_schema({
    "literal": nullable({"type": "string"}), "streetMarking": nullable({"type": "string"}),
    "box": nullable(BOX), "surface": {"type": "string", "enum": ["door", "gate", "unknown"]},
    "mount": {"type": "string", "enum": ["wall", "door", "gate", "gatepost", "fixed_mailbox", "movable", "unknown"]},
})


FIXED_MOUNTS = frozenset(("wall", "door", "gate", "gatepost", "fixed_mailbox"))


@dataclass(frozen=True)
class RegisteredGatepost:
    run: str
    sha256: str
    cue: str
    left: list
    right: list
    marker: list

    def position(self):
        width = self.right[0] - self.left[0]
        x = (self.marker[0] + self.marker[2]) / 2
        y = (self.marker[1] + self.marker[3]) / 2
        return (x - self.left[0]) / width, (min(self.left[1], self.right[1]) - y) / width

    def evidence(self):
        return {"run": self.run, "sha256": self.sha256, "leftPost": self.left, "rightPost": self.right,
                "registeredMarker": self.marker}


def registered_gatepost(house, pose, box):
    """Project onto the original street survey that identified each gate by its physical posts."""
    boundary = house.get("gateBoundary") or {}
    if not boundary.get("run") or not pose or not box:
        return None
    for view in boundary.get("views", []):
        reference_pose = view["pose"]
        if reference_pose["pano"] != pose["pano"] or not view.get("sha256"):
            continue
        marker = project_box(pose, box, reference_pose)
        if not marker:
            continue
        left, right = view["leftPost"], view["rightPost"]
        width = right[0] - left[0]
        x, y = (marker[0] + marker[2]) / 2, (marker[1] + marker[3]) / 2
        # A concrete column extends a little beyond the inside edge of the gate leaves.
        # The annotated post coordinates are rounded on a 0–1000 grid. Allow half a
        # grid unit when comparing a reprojected floating-point marker to that edge.
        # Registration only nominates the crop for two reads and a visual ownership check.
        margin = min(24, width * .10) + .5
        if (width > 0 and left[0] - margin <= x <= right[0] + margin
                and min(left[1], right[1]) - min(260, width * 1.1) <= y < max(left[1], right[1])):
            return RegisteredGatepost(boundary["run"], view["sha256"], boundary["cue"], left, right, marker)
    return None


def same_marker(first, second):
    """An independent reader must point to the same small object in the original photo."""
    for i in (0, 1):
        a, b = first[i + 2] - first[i], second[i + 2] - second[i]
        overlap = min(first[i + 2], second[i + 2]) - max(first[i], second[i])
        if overlap < .5 * max(a, b):
            return False
    return True


def framed_literal(number, street):
    literal = plate_literal(number)
    if not literal:
        return None, None
    before, separator, after = literal.rpartition("/")
    if separator and (code := agreed_street_marking(after, after)):
        if street and not agreed_street_marking(code, street):
            return None, None
        return plate_literal(before), code
    return literal, street


STREET_MARK = r"(?:JALAN|JLN\.?|J)\s*(?:DT\s*)?[-./]?\s*[0-9]{1,3}"


def separate_inscription(value):
    """Split visibly separated street labels without removing attached house/unit prefixes."""
    if not isinstance(value, str) or len(value) > 80:
        return None, None
    value = value.strip()
    for pattern in (rf"(?P<street>{STREET_MARK})\s*[/\n]\s*(?P<number>.+)",
                    rf"(?P<number>.+?)\s*[/\n]\s*(?P<street>{STREET_MARK})",
                    r"(?P<number>.+?)(?P<street>J\s*/\s*[0-9]{1,3})"):
        if match := re.fullmatch(pattern, value, re.I):
            number, street = match["number"].strip(), match["street"]
            if literal := plate_literal(number):
                return literal, agreed_street_marking(street, street)
    return None, None


def paired_plate_reads(first, second):
    """Compare blind readings, including a street label one reader transcribed inline."""
    left, left_street = framed_literal(first.get("number"), first.get("streetMarking"))
    right, right_street = framed_literal(second.get("number"), second.get("streetMarking"))
    street = agreed_street_marking(left_street, right_street)
    if not left or compare_literal(left) != compare_literal(right):
        # A separate label from one reader must match an explicit split in the other
        # reader's actual number field. Never use the expected survey number or street.
        for number, label, other in ((left, left_street, second), (right, right_street, first)):
            split, code = separate_inscription(other.get("number"))
            other_label = other.get("streetMarking")
            if (number and split and agreed_street_marking(label, code)
                    and (not other_label or agreed_street_marking(other_label, code))
                    and compare_literal(split) == compare_literal(number)):
                left, street = number, code
                break
        else:
            return None, None, None
    elif not (left_street or right_street) and re.search(r"\dJ\s*/\s*\d{1,3}$", left, re.I):
        # Both independent reads saw the printed J/ separator. A suffix like -J1
        # or a house/unit slash with only digits is still part of the house number.
        left, street = separate_inscription(left)
    inscription = None
    for value in (first.get("inscription"), second.get("inscription"), first.get("number"), second.get("number")):
        number, code = separate_inscription(value)
        if street and code == street and compare_literal(number) == compare_literal(left):
            inscription = value.strip()
            break
        if not inscription and compare_literal(plate_literal(value)) == compare_literal(left):
            inscription = value.strip()
    return left, street, inscription


def uncertain_slash(literal, pose, box):
    # With tiny glyphs, a street-code J can be misread as a digit by both readers.
    return bool(literal and box[3] - box[1] < 30 and pose["fov"] > 18 and re.search(r"/\s*\d{1,3}$", literal))


def agreed_visible_prefix(first, second):
    if not (first.get("visiblePrefix") or second.get("visiblePrefix")):
        return None
    first_text = readable_prefix(first.get("visiblePrefix") or first.get("number"))
    second_text = readable_prefix(second.get("visiblePrefix") or second.get("number"))
    if first_text and second_text:
        shared = []
        for a, b in zip(first_text, second_text):
            if a != b:
                break
            shared.append(a)
        return readable_prefix("".join(shared))
    return None


def verify_gatepost_crop(store, provider, raw, box, registration, first, second, surface, mount, *, overview=None):
    check = {"reason": "unreadable", "literal": None, "box": box, "model": provider.vision_model}
    literal, marking, inscription = paired_plate_reads(first, second)
    prefix = agreed_visible_prefix(first, second) if not literal else None
    if not literal and not prefix:
        return check
    check.update(reason="wrong_house", surface=surface, streetMarking=marking)
    if literal:
        check["candidate"] = literal
    if surface not in ("gate", "door"):
        return check
    if registration:
        reference = store.frontage_photo(registration.run, registration.sha256)
        reference_context = (
            f"The target is {registration.cue}. In the second photo, the ground bases of its left and right "
            f"posts are {registration.left} and {registration.right} on a 0–1000 scale. The marker projects to "
            f"{registration.marker} in that same photo. Judge which gate the actual post or wall connects to."
        )
    elif overview:
        reference, reference_context = overview
    else:
        return check
    if reference is None:
        return check
    owned = provider.verify_plate_house(
        raw, box, "Locate the fixed object on its physical support and follow the adjoining driveway and porch.",
        reference,
        reference_context + " Treat an ambiguous shared pillar, another driveway or a movable object as unverified.",
    )
    if not owned["sameHouse"] or owned["surface"] != surface:
        return check
    check.update(reason="confirmed" if literal else "partial_plate", literal=literal, mount=mount, blindLiteral=literal,
                 readsAgreed=True, ownershipVerified=True,
                 verificationBasis="registered_gatepost_crop" if registration else "target_frontage_crop")
    if inscription:
        check["inscription"] = inscription
    if registration:
        check["frontageReference"] = registration.evidence()
    if prefix:
        check["visiblePrefix"] = prefix
    check.pop("candidate", None)
    return check


def read_suspect_marker(store, provider, raw, box, registration, pose, *, overview=None, blind_crop=None):
    """Read the pixels independently of the camera's ownership classification."""
    blind, crop = blind_crop if blind_crop is not None else provider.blind_read(raw, box)
    check = {"reason": "unreadable", "literal": None, "box": box, "model": provider.vision_model}
    literal = plate_literal(blind.get("number"))
    if not (literal or readable_prefix(blind.get("visiblePrefix"))) or uncertain_slash(literal, pose, box):
        return check, crop
    mounted = provider.read_mounted_marker(raw, box)
    marker = image_box(mounted.get("box"))
    if mounted.get("mount") not in FIXED_MOUNTS or not marker or not same_marker(box, marker):
        return {**check, "reason": "ambiguous"}, crop
    second = {"number": mounted.get("literal"), "streetMarking": mounted.get("streetMarking"),
              "visiblePrefix": mounted.get("visiblePrefix"), "inscription": mounted.get("inscription")}
    if uncertain_slash(plate_literal(second["number"]), pose, box):
        return check, crop
    return verify_gatepost_crop(store, provider, raw, box, registration, blind, second,
                                mounted["surface"], mounted["mount"], overview=overview), crop


DETAIL_MARKER = object_schema({key: FIXED_SIGN_SCHEMA["properties"][key] for key in ("box", "surface", "mount")})


def locate_same_marker(provider, original, source_box, candidate, focus=None):
    prompt = (
        f"The second photo is the reference. Its small fixed marker at {source_box} on a 0–1000 scale is the subject. "
        "Locate the exact same physical plaque in the FIRST photo by its post, adjoining gate or wall, "
        "and the materials. Return a tight 0–1000 box of the plaque in the first photo and identify its mount. "
        "If the plaque is fully obscured or appears to be a different fixture, return null for box. Ignore all text."
    )
    if focus:
        prompt += f" The camera aimed near {focus} in the first image."
    mounted = provider.inspect_reverse_frames("gatepost_detail", DETAIL_MARKER, prompt, [candidate, original])
    marker = image_box(mounted.get("box"))
    if not marker or mounted.get("mount") not in FIXED_MOUNTS:
        return None
    if focus and any(abs((marker[i] + marker[i + 2] - focus[i] - focus[i + 2]) / 2) > 235 for i in (0, 1)):
        return None
    return {**mounted, "box": marker}


def native_gatepost_detail(store, provider, house, shot, raw, box, registration):
    """Reframe a known marker once, using a sharper frontal view if the same post is visible there."""
    sight, region = shot, box
    if shot["pose"].get("viewAngle") != "frontal":
        expected_x, expected_y = registration.position()
        for image in house["shots"]:
            pose = image.get("pose") or {}
            marker = image_box((image.get("reading") or {}).get("box"))
            if not image.get("filename") or pose.get("viewAngle") != "frontal":
                continue
            alternative = registered_gatepost(house, pose, marker)
            if alternative:
                x, y = alternative.position()
                if abs(x - expected_x) < .12 and abs(y - expected_y) < .22:
                    sight, region = image, marker
                    break
    adjusted = reframe(sight["pose"], region, 10)
    if not adjusted:
        return None
    pose, focus = adjusted
    frame = provider.native_frame(pose)
    if not frame:
        return None
    _, original = frame
    mounted = locate_same_marker(provider, raw, box, original, focus)
    if not mounted:
        return None
    marker = mounted["box"]
    first, crop = provider.blind_read(original, marker)
    second, _ = provider.blind_read(original, marker, distinguish_glyphs=True)
    check = verify_gatepost_crop(store, provider, raw, box, registration, first, second,
                                mounted["surface"], mounted["mount"])
    if check["reason"] == "confirmed":
        check["verificationBasis"] = "registered_gatepost_native_crop"
    check["detail"] = {"pose": pose, "box": marker, "attempt": sight["attempt"], "sourceDigest": sight["sha256"]}
    return check, crop, original


def same_opening(left, right):
    if not left or not right:
        return False
    width = max(0, min(left[2], right[2]) - max(left[0], right[0]))
    height = max(0, min(left[3], right[3]) - max(left[1], right[1]))
    area = width * height
    total = (left[2] - left[0]) * (left[3] - left[1]) + (right[2] - right[0]) * (right[3] - right[1])
    return area > .58 * (total - area)


def duplicate_exteriors(first, second, geo=None, targets=()):
    if not first or not second:
        return False
    a, b = parsed(first["pose"]), parsed(second["pose"])
    left = (parsed(first["search"]) or {}).get("gateBox")
    right = (parsed(second["search"]) or {}).get("gateBox")
    if not (a and b and left and right):
        return False
    if a["pano"] == b["pano"]:
        return same_opening(left, project_box(b, right, a))
    if geo and len(targets) == 2 and same_row(geo, *targets):
        for target in targets:
            first_point, second_point = (gate_projection(geo, target, pose, box) for pose, box in ((a, left), (b, right)))
            if first_point is not None and second_point is not None and first_point.distance(second_point) < 1.25:
                return True
    return False


def duplicate_gate_pairs(store, run, houses):
    previous_shot = None
    previous_home = None
    geo = None
    for home in houses:
        shots = store.house_shots(run, home["id"])
        primary = next((s for s in shots if s["role"] == "exterior"), None)
        if previous_home is not None:
            targets = [parsed(h["target"]) for h in (previous_home, home)]
            if geo is None:
                geo = SurveyGeometry(shape(targets[0]["geometry"]))
            reported = ((parsed(previous_home["result"]) or {}).get("sharedGateWith") == home["seq"]
                        or (parsed(home["result"]) or {}).get("sharedGateWith") == previous_home["seq"])
            if reported or duplicate_exteriors(previous_shot, primary, geo, targets):
                yield previous_home, home
        previous_home, previous_shot = home, primary


def evidence_frames(store, run, geo, pair):
    low, high = [h["seq"] for h in pair]
    homes = [home for home in store.houses(run) if low - 1 <= home["seq"] <= high + 1]
    frames = []
    for home in homes:
        target = parsed(home["target"])
        if home["seq"] < low and not same_row(geo, target, parsed(pair[0]["target"])):
            continue
        if home["seq"] > high and not same_row(geo, parsed(pair[1]["target"]), target):
            continue
        shots = [s for s in store.house_shots(run, home["id"]) if s["filename"] and parsed(s["pose"])]
        if not shots:
            continue
        broad = [s for s in shots if parsed(s["pose"])["fov"] >= 45]
        if not broad:
            continue
        first, *others = broad
        selected = [first]
        if low <= home["seq"] <= high and others:
            origin = parsed(first["pose"])
            def diversity(s):
                pose = parsed(s["pose"])
                return (pose["pano"] != origin["pano"], angular_gap(origin["heading"], pose["heading"]), pose["fov"])
            selected.append(max(others, key=diversity))
        for shot in selected:
            pose = parsed(shot["pose"])
            raw = store.photo(run, shot["filename"], digest=shot["digest"])
            if raw is None:
                raise SurveyError("missing_evidence", "The original Street View photo is missing or has changed.", 409)
            frames.append({"order": home["seq"], "shot": shot, "pose": pose, "raw": raw, "target": target})
    return frames


def gate_projection(geo, target, pose, box):
    """Intersect the photographed driveway with its approximate street-facing edge."""
    _, _, front, _, _ = geo.target(target)
    camera = geo.local_point(pose["point"])
    heading, _ = image_ray(pose, (box[0] + box[2]) * SIZE / 2000, box[3] * SIZE / 1000)
    yaw = radians(heading)
    ray = LineString([(camera.x, camera.y), (camera.x + 65 * sin(yaw), camera.y + 65 * cos(yaw))])
    # A gate can lie right on a digitized parcel edge. Bound this tolerance to a fraction of a gate width.
    a, b = front.coords[0], front.coords[-1]
    tolerance = min(1.4, front.length * .22)
    dx, dy = (b[0] - a[0]) / front.length, (b[1] - a[1]) / front.length
    extended = LineString([(a[0] - dx * tolerance, a[1] - dy * tolerance),
                           (b[0] + dx * tolerance, b[1] + dy * tolerance)])
    point = ray.intersection(extended)
    return point if not point.is_empty and point.geom_type == "Point" else None


def ordered_gates(geo, pair, points):
    _, _, a, _, _ = geo.target(parsed(pair[0]["target"]))
    _, _, b, _, _ = geo.target(parsed(pair[1]["target"]))
    before, after = (front.interpolate(.5, normalized=True) for front in (a, b))
    x, y = after.x - before.x, after.y - before.y
    distance = before.distance(after)
    if not distance:
        return False
    # Visually distinct jambs must project to independent entrances in survey order.
    return ((points[1].x - points[0].x) * x + (points[1].y - points[0].y) * y) / distance > max(1.2, .22 * distance)


def assign_gates(geo, pair, frames, analysis):
    if not analysis["distinctAdjacentEntrances"]:
        return None
    by_order = {m["order"]: m for m in analysis["members"]}
    assignments = []
    for home in pair:
        member = by_order.get(home["seq"])
        observations = []
        if member and member["cue"].strip():
            for obs in member["observations"]:
                n = obs["frame"]
                box = image_box(obs["gate"])
                if not 1 <= n <= len(frames) or not box:
                    continue
                frame = frames[n - 1]
                if frame["order"] != home["seq"]:
                    continue
                point = gate_projection(geo, frame["target"], frame["pose"], box)
                if point is not None:
                    observations.append((frame, box, point))
        if not observations:
            return None
        assignments.append((member["cue"], observations))
    if not ordered_gates(geo, pair, [observations[0][2] for _, observations in assignments]):
        return None
    for frame, left, _ in assignments[0][1]:
        for other, right, _ in assignments[1][1]:
            if frame["pose"]["pano"] == other["pose"]["pano"] and same_opening(left, project_box(other["pose"], right, frame["pose"])):
                return None
    return assignments


def read_fixed_sign(provider, frame, box, cue, reference, reference_gate):
    reading = provider.find_frontage_sign(frame["raw"], box, cue)
    literal = plate_literal(reading["literal"])
    sign = image_box(reading["box"])
    surface = reading["surface"]
    if (not literal or not sign or surface not in ("door", "gate")
            or reading.get("mount") not in ("wall", "door", "gate", "gatepost", "fixed_mailbox")):
        return None
    target = f"The target is the home with {cue}; its designated visible gate occupies {box}."
    reference_context = f"The identified private entrance is {cue}; its gate occupies {reference_gate}."
    ownership = provider.verify_plate_house(frame["raw"], sign, target, reference["raw"], reference_context)
    if not ownership["sameHouse"] or ownership["surface"] != surface:
        return None
    blind, crop = provider.blind_read(frame["raw"], sign)
    literal, marking, inscription = paired_plate_reads(
        {"number": reading["literal"], "streetMarking": reading.get("streetMarking")}, blind)
    if not literal:
        return None
    shot = frame["shot"]
    result = {"plate": literal, "reason": "confirmed", "attempt": shot["seq"], "box": sign,
              "model": provider.vision_model, "captureSource": (parsed(shot["search"]) or {}).get("captureSource", "static"),
              "streetMarking": marking, "surface": surface, "mount": reading["mount"], "readsAgreed": True, "ownershipVerified": True}
    previous = parsed(shot["reading"]) or {}
    record = {**previous, "previous": {k: previous[k] for k in ("box", "surface", "reason") if k in previous},
              "reason": "confirmed", "literal": literal, "box": sign, "surface": surface, "belongs": True,
              "cue": "wall" if surface == "door" else "gatepost", "streetMarking": marking}
    if inscription:
        result["inscription"] = record["inscription"] = inscription
    return result, record, crop


def reconcile_gate_pair(store, run, provider, geo, first_home, second_home, blockers=()):
    pair = (first_home, second_home)
    orders = [home["seq"] for home in pair]
    frames = evidence_frames(store, run, geo, pair)
    base = {"status": "unresolved", "pairOrders": orders, "distinctGateCount": None,
            "views": [{"order": f["order"], "attempt": f["shot"]["seq"], "digest": f["shot"]["digest"]} for f in frames]}
    outputs = {h["id"]: {"resolution": {**base}, "result": None, "crop": None, "reading": None, "entrance": None}
               for h in pair}
    if (orders[1] != orders[0] + 1 or not same_row(geo, parsed(first_home["target"]), parsed(second_home["target"]))
            or not set(orders).issubset({frame["order"] for frame in frames})):
        return outputs
    descriptions = []
    for index, frame in enumerate(frames, 1):
        target, pose = frame["target"], frame["pose"]
        descriptions.append(f"Frame {index}: collected for slot {frame['order']}, approximate street frontage "
                            f"{endpoints(geo, target, pose, 'gate', 1000)}. The nearest gate to the image center might be another home.")
    prompt = (
        f"Inspect a continuous street row in survey order. Resolve just the two adjacent slots {orders}. "
        "Two first shots may center the exact same driveway. Use the other frames to trace physical entrances "
        "along the street. Images for slots outside this pair are bookends: identify the neighboring facades "
        "and exclude their gates from the pair. Inspect both image edges. Use roof/porch joints, fence dividers, "
        "driveways and gate posts to count independent private gates. One driveway can have two gate leaves. "
        "The listed gate extents are approximate geometry, not identities. For each slot within the pair, "
        "describe its distinct gate and house color/material in words, then list all its OWN frames in which "
        "that gate can be identified in order of clearest gate and connected facade. In each give the bounding "
        "box of the visible metal gate leaves, in normalized left,top,right,bottom 0–1000; clip at image edges. "
        "Require independent gates and verifiable survey order; set distinctAdjacentEntrances false if uncertain. "
        "Ignore absolutely all numbers and inscriptions. Supply no address numbers or presumed sequence. "
        "Describe the reason in English.\n" + "\n".join(descriptions))
    analysis = provider.reconcile_gate_views([frame["raw"] for frame in frames], prompt)
    for output in outputs.values():
        output["resolution"]["reason"] = analysis["explanation"]
    assignments = assign_gates(geo, pair, frames, analysis)
    if not assignments:
        return outputs
    homes = store.houses(run)
    for home, (cue, observations) in zip(pair, assignments, strict=True):
        output = outputs[home["id"]]
        ref, gate, _ = observations[0]
        refshot = ref["shot"]
        output["resolution"].update(status="distinct", cue=cue, attempt=refshot["seq"], sourceDigest=refshot["digest"],
                                    gateBox=gate, distinctGateCount=2,
                                    gateObservations=[{"attempt": f["shot"]["seq"], "sourceDigest": f["shot"]["digest"],
                                                       "gateBox": box} for f, box, _ in observations])
        entrance = parsed(home["entrance"])
        prior = None
        if entrance:
            prior = {**entrance, "gate": None, "gateSeen": True, "gateFree": False, "primary": None, "status": "unlocated",
                     "basis": {k: v for k, v in (entrance.get("basis") or {}).items() if k != "gate"}}
            # A coordinate from the disputed primary photograph cannot stand in for a newly identified gate.
            output["entrance"] = prior
        own_blockers = [*blockers, *(geo.polygon(parsed(h["target"])) for h in homes if h["id"] != home["id"])]
        for frame, box, _ in observations:
            shot = frame["shot"]
            updated = opening_record(geo, frame["target"], shot, {"targetVisible": True, "gate": box}, prior, own_blockers)
            if updated["gate"]:
                updated["basis"]["gate"].update(method="distinct_gate_ray", sourceDigest=shot["digest"])
                output["entrance"] = updated
                break
        if (parsed(home["result"]) or {}).get("plate"):
            continue
        occupied = {compare_literal(data["plate"]) for h in homes if abs(h["seq"] - home["seq"]) == 1
                    and same_row(geo, parsed(h["target"]), parsed(home["target"]))
                    and (data := parsed(h["result"]) or {}).get("plate")}
        for frame, box, _ in observations:
            checked = read_fixed_sign(provider, frame, box, cue, ref, gate)
            if checked and compare_literal(checked[0]["plate"]) not in occupied:
                output["result"], output["reading"], output["crop"] = checked
                break
    reads = [o for o in outputs.values() if o["result"]]
    if len(reads) == 2 and compare_literal(reads[0]["result"]["plate"]) == compare_literal(reads[1]["result"]["plate"]):
        for output in reads:
            output.update(result=None, reading=None, crop=None)
    return outputs
