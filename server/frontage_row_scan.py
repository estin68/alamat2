"""Photograph one physical frontage at a time in a selected row."""
import math
import os

import cv2
import numpy as np
from PIL import Image, ImageDraw
from shapely.affinity import translate
from shapely.geometry import LineString, Point
from shapely.ops import substring

from facade_transcription import BOX_SCHEMA, CROP_PROMPT, CROP_SCHEMA, crop_for_mark, localized_box, overlaps, valid_box
from google_selection_reader import detail_pose, ocr_plates, plate_number, plate_text, reproject_plaque
from google_selection_scan import point_on_row
from google_survey_capture import SIZE, azimuth, center, evidence_preview, gate_pixels, image_ray, make_pose, ray_pixel, shifted
from google_survey_scan import capture_for, capture_pair_key, evaluate, gate_capture, segment_report
from house_number_vision import RESCUE_MODEL, VisionError, ask_vision, count_vision_dispatches, image_input, object_schema
from street_survey import angular_gap


NULL_BOX = {"anyOf": [BOX_SCHEMA, {"type": "null"}]}
NULL_POINT = {"anyOf": [{"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2},
                        {"type": "null"}]}
SCENE = object_schema({
    "text": {"type": ["string", "null"]}, "completeInscription": {"type": "boolean"},
    "plaqueView": {"type": "string"}, "plaque": NULL_BOX, "opening": NULL_BOX,
    "threshold": NULL_POINT, "leftFoot": NULL_POINT, "rightFoot": NULL_POINT,
    "openingContinues": {"type": "string", "enum": ["left", "right", "neither"]},
})
FULL = [0, 0, SIZE, SIZE]
PROMPT = (
    "Inspect the street-facing home or premises at the camera aim. Find the physical address mark that "
    "serves this entrance. Look on BOTH end posts, the wall beside a shutter, outer gates, and behind the gate. "
    "A small round/oval sign or fixed metal digits count. Ignore advertisements, bins, vehicles, watermarks "
    "and signs on another property. Transcribe only an unambiguously legible complete inscription, including "
    "its printed letters and separators; otherwise use null text. Still locate a visible unreadable plaque. "
    "The first image is the entire photograph. All remaining named images are local enlargements of those same "
    "pixels. Give the tight plaque box in the named image plaqueView. Give the whole opening box and threshold "
    "in the FIRST full image. For an outer gate or shutter, surround the actual movable opening from jamb to "
    "jamb, header to ground. The threshold is the point where its jamb NEAREST THE SIGN meets the ground. "
    "A sign on a shared post belongs to a door only when the scene shows the connection. If the opening or "
    "connection is unclear or the threshold is hidden, use null there. Also report leftFoot and rightFoot "
    "individually at the visible ground contact of each jamb of that opening. Show the jambs of ONE gate "
    "or ONE shutter opening between fixed posts. A seam between movable leaves is not a jamb. "
    "If no plate is seen and the identifiable main opening continues "
    "past one side of the photograph, report which side. A blank lamp, light reflector, doorbell or utility "
    "fitting is not an unreadable plaque. Actively inspect the surfaces beside those objects for lettering. "
    "Use left,top,right,bottom boxes and "
    "[x,y] points normalized to 0–1000 in the specified image. Never infer text from a street or a sequence."
)


def color_regions(photo):
    """Propose high-contrast painted plaques, including ones too small for text detection."""
    hsv = cv2.cvtColor(np.asarray(photo), cv2.COLOR_RGB2HSV)
    hue, saturation, value = np.moveaxis(hsv, -1, 0)
    luminance = cv2.cvtColor(np.asarray(photo), cv2.COLOR_RGB2GRAY)
    candidates = []
    for color in ((hue < 13) | (hue > 167), (hue >= 96) & (hue <= 135)):
        mask = np.uint8(color & (saturation >= 60) & (value >= 55))
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((2, 3), np.uint8), anchor=(1, 0))
        _, _, stats, _ = cv2.connectedComponentsWithStats(mask)
        for x, y, w, h, area in stats[1:]:
            x, y, w, h = map(int, (x, y, w, h))
            fill = area / (w * h)
            if not (4 <= w <= 100 and 3 <= h <= 52 and .95 <= w/h <= 6.8
                    and SIZE * .14 < y < SIZE * .88 and fill > .47):
                continue
            region = luminance[max(0, y-1):y+h+2, max(0, x-1):x+w+2]
            contrast = np.percentile(region, 95) - np.percentile(region, 10)
            if contrast >= 27:
                score = fill + min(.8, contrast/140) + .25 * (1.4 < w/h < 4.8) - .18 * abs(x+w/2-SIZE/2)/SIZE
                candidates.append((score, [x, y, x+w, y+h]))
    return [bounds for _, bounds in sorted(candidates, reverse=True)[:5]]


def inspect_frame(frame, pose, street, *, focus=None, context=None):
    image, digest = frame
    views = {"full": FULL}
    if focus:
        x, y = center(focus)
        radius = max(32, 1.4 * max(focus[2] - focus[0], focus[3] - focus[1]))
        views["focus"] = [max(0, int(x-radius)), max(0, int(y-radius)),
                          min(SIZE, math.ceil(x+radius)), min(SIZE, math.ceil(y+radius))]
    for name, left, right in (("left", 0, 365), ("right", 275, SIZE)):
        views[name] = [left, 125, right, 545]
    _, hints = ocr_plates(image, street)
    for hint in color_regions(image):
        if not any(overlaps(hint, other) for other in hints):
            hints.append(hint)
    for i, (x0, y0, x1, y1) in enumerate(hints):
        pad = max(12, y1 - y0)
        views[f"detail{i}"] = [max(0, int(x0-pad)), max(0, int(y0-pad)),
                               min(SIZE, math.ceil(x1+pad)), min(SIZE, math.ceil(y1+pad))]
    content = [{"type": "input_text", "text": PROMPT}]
    for name, bounds in views.items():
        region = [round(b * 1000 / SIZE) for b in bounds]
        content.append({"type": "input_text", "text": f"{name}: region {region} in full."})
        with image.crop(bounds) as crop:
            content.append(image_input(crop, 1000, minimum=900 if name != "full" else 0,
                                       model=RESCUE_MODEL, lossless=True))
    if context:
        wide, parent = context
        content.append({"type": "input_text", "text":
            "opening_scene: wider exposure at this SAME camera. Read the plaque in the close photo above. "
            "For opening, threshold, leftFoot and rightFoot use ONLY this wider image, coordinates 0–1000. "
            "The orange outline shows where the detail was aimed. Use the actual gate or shutter immediately "
            "served by its plaque, even when it occupies only one side of this wider frame."})
        with wide[0].copy() as guide:
            ImageDraw.Draw(guide).rectangle(parent["read"].get("plaque") or parent["steeringBox"],
                                             outline=(255,170,45), width=1)
            content.append(image_input(guide, SIZE, model=RESCUE_MODEL, lossless=True))
    data = ask_vision(os.environ.get("OPENAI_API_KEY"), RESCUE_MODEL, "physical_frontage_read", SCENE,
                      content, 800, timeout=55, reasoning="medium")
    reading = {"state": "inspected", "digest": digest, "marks": [], "focus": [], "gates": [],
               "continues": data["openingContinues"]}
    local = views.get(data["plaqueView"])
    if local is None or not valid_box(data["plaque"]):
        return reading
    x, y, right, bottom = local
    box = [offset + n * span / 1000 for offset, n, span in
           zip((x, y, x, y), data["plaque"], (right-x, bottom-y, right-x, bottom-y), strict=True)]
    # The reader supplies both the original bbox and the ground landmark from the very same exposure.
    if context:
        wide, parent = context
        projected = reproject_plaque(box, pose, parent["pose"])
        gate = opening_reference(data, parent["pose"], wide[1], projected) if projected else None
    else:
        gate = opening_reference(data, pose, digest, box)
    reading.update(plaque=box, opening=gate)
    literal = plate_text(data["text"], street) if data["completeInscription"] else None
    parsed = plate_number(literal, street)
    if parsed:
        reading["marks"] = [{"number": parsed[0], "coded": parsed[1], "literal": literal, "box": box,
                             "angle": image_ray(pose, *center(box)), "gate": gate, "requireInnerDoor": False,
                             "reader": "openai", "appearance": None}]
    else:
        reading["focus"] = [{"box": box, "reason": "unreadable"}]
    return reading


def opening_reference(data, pose, digest, plaque):
    box, threshold = data["opening"], data["threshold"]
    if not (valid_box(box)
            and 4 <= box[0] < box[2] <= 996 and box[3] <= 990
            and box[2] - box[0] >= .25 * (box[3] - box[1])):
        return None
    bounds = gate_pixels(box)
    px, py = center(plaque)
    allowance = max(16, .22 * (bounds[2]-bounds[0]))
    if not (bounds[0]-allowance <= px <= bounds[2]+allowance and bounds[1]-30 <= py <= bounds[3]+10):
        return None
    def foot_angle(point):
        # The distant foot of an oblique gate is higher in the image than the near foot.
        if (point and len(point) == 2 and all(type(v) is int and 0 <= v <= 1000 for v in point)
                and box[0] - 35 <= point[0] <= box[2] + 35
                and box[1] + .5 * (box[3] - box[1]) <= point[1] <= box[3] + 30):
            return image_ray(pose, *(v * SIZE / 1000 for v in point))[0]

    feet = {}
    for side, index in (("left", 0), ("right", 2)):
        point = data[side + "Foot"]
        if point and abs(point[0] - box[index]) <= max(38, .15 * (box[2] - box[0])):
            angle = foot_angle(point)
            if angle is not None:
                feet[side] = angle
    near = "left" if px < center(bounds)[0] else "right"
    edge = box[0 if near == "left" else 2]
    heading = foot_angle(threshold) if threshold and abs(threshold[0] - edge) <= max(38, .15*(box[2]-box[0])) else None
    near_measured = heading is not None
    if heading is None:
        if not feet:
            return None
        heading = feet.get(near, next(iter(feet.values())))
    return {"pose": pose, "digest": digest, "box": bounds, "heading": heading, "wholeOpening": True,
            "plaqueBox": plaque, "feet": feet, "nearMeasured": near_measured, "nearSide": near,
            "footPixels": {side: gate_pixels(data[side + "Foot"]) for side in feet}}


def reread_original_detail(image, reading, pose, street):
    """One crop-only reread of a substantial physical mark already found in a detail exposure."""
    box = reading.get("plaque")
    if (not box or reading.get("marks") or reading.get("rejection") or reading.get("cropReread")
            or box[2] - box[0] < 32 or box[3] - box[1] < 12):
        return
    reading["cropReread"] = True
    crop, bounds = crop_for_mark(image, box)
    with crop:
        content = [{"type": "input_text", "text": CROP_PROMPT +
                    " Give the character box on the FIRST original color crop. "
                    "A complete reading requires seeing every character. Leave obscured text null."},
                   image_input(crop, 1100, minimum=600, model=RESCUE_MODEL, lossless=True)]
        gray = cv2.cvtColor(np.asarray(crop), cv2.COLOR_RGB2GRAY)
        contrast = cv2.createCLAHE(clipLimit=1.8, tileGridSize=(4, 4)).apply(gray)
        with Image.fromarray(contrast) as enhanced:
            content.append(image_input(enhanced, 1100, minimum=600, model=RESCUE_MODEL, lossless=True))
    try:
        response = ask_vision(os.environ.get("OPENAI_API_KEY"), RESCUE_MODEL, "read_original_plaque_crop",
                              CROP_SCHEMA, content, 380, timeout=40, reasoning="medium")
    except VisionError:
        return
    literal = plate_text(response["text"], street)
    parsed = plate_number(literal, street)
    located = localized_box(response, bounds)
    if parsed and located and overlaps(box, located):
        reading["focus"] = []
        reading["marks"] = [{"number": parsed[0], "coded": parsed[1], "literal": literal, "box": box,
                             "angle": image_ray(pose, *center(box)), "gate": reading.get("opening"),
                             "requireInnerDoor": False, "reader": "openai", "appearance": None}]


def same_feature(photos):
    if not all(photo.get("scene") for photo in photos):
        return False
    prompt = ("These are independent street cameras. Is the same fixed plate attached to the same physical "
              "entrance in both? The red box marks the plate and the yellow box the opening. Compare the side "
              "of the jamb, wall, gate or shutter construction and permanent architectural details, allowing "
              "for perspective. Different openings on the same building and similar lettering are insufficient. "
              "Return false when uncertain.")
    content = [{"type": "input_text", "text": prompt}]
    for photo in photos:
        content.append({"type": "input_image", "image_url": photo["scene"], "detail": "high"})
    return ask_vision(os.environ.get("OPENAI_API_KEY"), RESCUE_MODEL, "same_row_entrance",
                      object_schema({"same": {"type": "boolean"}}), content, 400, timeout=45)["same"]


def locate_pair_opening(shots, literal, state, client):
    """When a jamb is obscured, compare the original scenes around two independently read signs."""
    cameras = {}
    for shot in shots.values():
        for mark in shot["read"]["marks"]:
            if mark["literal"] == literal:
                cameras[shot["pose"]["pano"]] = shot, mark
    if len(cameras) != 2:
        return False
    identity = "|".join(sorted(s["read"]["digest"] for s, _ in cameras.values()))
    reviews = state.setdefault("openingReviews", {})
    if identity in reviews:
        return False
    geometry = object_schema({"opening": NULL_BOX, "threshold": NULL_POINT, "leftFoot": NULL_POINT, "rightFoot": NULL_POINT})
    schema = object_schema({"same": {"type": "boolean"}, "first": geometry, "second": geometry})
    content = [{"type": "input_text", "text": (
        "Examine the two street photographs. Each outlined area locates a physical address plaque found "
        "independently at that camera. Decide whether BOTH plaques and the entrances they serve are the same "
        "physical objects. Check fixed details on the post, gate or shutter and its surrounding walls. "
        "Do not transcribe text. If different or uncertain return same false. For EACH full image separately "
        "bound the opening between its fixed supporting posts. Include the whole movable gate or shutter "
        "between those posts, including joined leaves. Mark leftFoot and rightFoot only where you can "
        "see their actual ground contacts, and threshold at the visible foot of the jamb closest to the sign. "
        "A plant can hide just one foot. Use null for that foot and still locate the other if visible. "
        "The wall beyond the post and an adjoining gate are outside the opening. All coordinates are "
        "0–1000, boxes [left,top,right,bottom] and points [x,y], relative to their own full image."
    )}]
    anchors = []
    for source, mark in cameras.values():
        choices = sorted((s for s in shots.values() if s["pose"]["pano"] == source["pose"]["pano"]
                          and s["read"].get("digest")), key=lambda s: -s["pose"]["fov"])
        for wide in choices:
            bounds = reproject_plaque(mark["box"], source["pose"], wide["pose"])
            if bounds and all(0 <= n <= SIZE for n in bounds):
                break
        else:
            return False
        frame = client.image(wide["pose"])
        if not frame or frame[1] != wide["read"]["digest"]:
            return False
        anchors.append((mark, wide, bounds))
        with frame[0].copy() as guide:
            l, t, r, b = bounds
            ImageDraw.Draw(guide).rectangle([l-3, t-3, r+3, b+3], outline=(255, 166, 25), width=1)
            content.append(image_input(guide, SIZE, model=RESCUE_MODEL, lossless=True))
    try:
        data = ask_vision(os.environ.get("OPENAI_API_KEY"), RESCUE_MODEL, "same_opening_geometry", schema,
                          content, 850, timeout=50, reasoning="medium")
    except VisionError:
        return False
    reviews[identity] = data["same"]
    if not data["same"]:
        return False
    gates = [opening_reference(data[name], wide["pose"], wide["read"]["digest"], plaque)
             for name, (_, wide, plaque) in zip(("first", "second"), anchors, strict=True)]
    if not all(gates):
        return False
    for (mark, _, _), gate in zip(anchors, gates, strict=True):
        mark["gate"] = gate
    captures = [gate_capture(g)["capture"] for g in gates]
    state["matches"][capture_pair_key(captures)] = True
    return True


def wall_pose(route, stop, wall, road):
    camera = route.point(stop)
    # A roof ends at its eaves. Include space in front of the wall and beyond both jambs.
    ends = [Point(p) for p in wall.coords]
    bearing = azimuth(ends[0], ends[-1])
    pad = min(3, max(1.8, wall.length * .17))
    ends = [shifted(ends[0], bearing + 180, pad), shifted(ends[-1], bearing, pad)]
    near = [shifted(p, azimuth(p, road.interpolate(road.project(p))), min(2., .25 * road.distance(p))) for p in ends]
    bearings = [azimuth(camera, p) for p in near]
    gap = (bearings[-1] - bearings[0] + 180) % 360 - 180
    heading = bearings[0] + gap / 2
    return make_pose(stop, heading, -7, max(52, min(110, math.ceil(abs(gap) + 10))))


def row_camera(route, road, station, state, client, checkpoint):
    point = route.coordinate(road.interpolate(max(0, min(road.length, station))))
    location = f"{point['lat']:.7f},{point['lng']:.7f}"
    lookup = state.setdefault("metadata", {})
    stops = state.setdefault("stops", {})
    if location not in lookup:
        stop = client.metadata(location)
        if stop and road.distance(route.point(stop)) <= 8 and abs(road.project(route.point(stop)) - station) <= 11:
            stops[stop["pano"]] = stop
            lookup[location] = stop["pano"]
        else:
            lookup[location] = None
        checkpoint()
    return stops.get(lookup[location])


def visible_gate_plane(gate, origin):
    """Use visible ground contacts for camera steering only. Registry coordinates require stereo."""
    if not gate or len(gate.get("footPixels", {})) != 2:
        return None
    ends = []
    for side in ("left", "right"):
        heading, pitch = image_ray(gate["pose"], *gate["footPixels"][side])
        if not -55 < pitch < -5:
            return None
        ends.append(shifted(origin, heading, 2.35 / math.tan(math.radians(-pitch))))
    if 1 <= ends[0].distance(ends[1]) <= 15:
        return LineString(ends)


def second_pose(route, road, aim, shot, state, client, checkpoint, *, exclude=()):
    mark = shot["read"]["marks"][0]
    first = shot["pose"]
    origin = route.point(first)
    bearing = mark["angle"][0]
    gate = mark["gate"]
    plane = visible_gate_plane(gate, origin)

    def target(angle):
        if plane is not None:
            left, right = (Point(xy) for xy in plane.coords)
            along = azimuth(left, right)
            wall = LineString([shifted(left, along+180, 2.5), shifted(right, along, 2.5)])
            hit = wall.intersection(LineString([origin, shifted(origin, angle, 30)]))
            if not hit.is_empty and hit.geom_type == "Point":
                return hit
        return point_on_row(road, aim, origin, angle) or shifted(origin, angle, origin.distance(aim))

    plaque = target(bearing)
    edges = []
    if plane is not None:
        edges = [Point(xy) for xy in plane.coords]
    elif gate:
        left, top, right, bottom = gate["box"]
        for x in (left, right):
            angle, _ = image_ray(gate["pose"], x, (top + bottom) / 2)
            edges.append(target(angle))
    station = road.project(plaque)
    origin_station = road.project(origin)

    def score(stop):
        camera = route.point(stop)
        parallax = angular_gap(bearing, azimuth(camera, plaque))
        if (stop["pano"] != first["pano"] and stop["pano"] not in exclude
                and 3 <= origin.distance(camera) <= 23 and 16 <= parallax <= 100
                and camera.distance(plaque) <= 25 and stop.get("date") == first.get("date")):
            foot = road.interpolate(station)
            oblique = angular_gap(azimuth(plaque, foot), azimuth(plaque, camera))
            return .7 * abs(parallax - 42) + .8 * oblique + .6 * camera.distance(plaque)
        return float("inf")

    stops = state["stops"].values()
    # Compare the two adjacent physical positions. Reuse stops already located for this row.
    direction = 1 if station >= origin_station else -1
    for offset in (direction, -direction):
        desired = origin_station + offset * 9
        if not any(abs(road.project(route.point(s)) - desired) < 3 for s in stops):
            row_camera(route, road, desired, state, client, checkpoint)
    choices = [(score(s), s["pano"], s) for s in stops if math.isfinite(score(s))]
    if not choices:
        return None
    stop = min(choices)[2]
    camera = route.point(stop)
    bearings = [azimuth(camera, p) for p in [plaque, *edges]]
    mid = bearings[0]
    deltas = [(angle - mid + 180) % 360 - 180 for angle in bearings]
    heading = mid + (min(deltas) + max(deltas)) / 2
    fov = max(54, min(106, math.ceil(max(deltas) - min(deltas) + 32)))
    pose = make_pose(stop, heading, -7, fov)
    height = origin.distance(plaque) * math.tan(math.radians(mark["angle"][1]))
    pixel = ray_pixel(pose, bearings[0], math.degrees(math.atan2(height, camera.distance(plaque))))
    if pixel:
        x, y = pixel
        radius = max(16, SIZE * 2 / max(7, camera.distance(plaque)))
        box = [max(0, x-radius), max(0, y-radius*.55), min(SIZE, x+radius), min(SIZE, y+radius*.55)]
        if box[0] < box[2] and box[1] < box[3]:
            return pose, box
    return pose, None


def on_same_post(plaque, suggested, gate):
    if not plaque or not gate:
        return False
    x, y = center(plaque)
    sx, sy = center(suggested)
    l, t, r, b = gate["box"]
    # A close-up can reveal a neighboring fitting on the *same post*. Keep the newly read sign
    # only where both rays land at the same jamb in the contextual exposure.
    for jamb in (l, r):
        if (max(abs(x-jamb), abs(sx-jamb)) <= max(12, .17 * (r-l))
                and min(y, sy) >= t-12 and max(y, sy) <= b+5 and abs(y-sy) <= max(15, .35 * (b-t))):
            return True
    return False


def centered_detail(shot):
    """Make one final optical correction if the enlargement actually found the sign off-axis."""
    read, pose = shot["read"], shot["pose"]
    box = read.get("plaque")
    if (not box or read["marks"] or read.get("rejection") or read.get("state") != "inspected"
            or not shot["mode"].endswith("_detail") or pose["fov"] < 9):
        return None
    x, y = center(box)
    extent = max(box[2] - box[0], box[3] - box[1])
    if extent < 30 or extent >= SIZE * .30 or math.hypot(x - SIZE/2, y - SIZE/2) < SIZE * .14:
        return None
    width = math.degrees(2 * math.atan(math.tan(math.radians(pose["fov"]/2)) * extent / (SIZE * .45)))
    orientation = image_ray(pose, x, y)
    return make_pose(pose, *orientation, max(5, min(round(width), pose["fov"] * .65)))


def remaining_refocus(work, result, pending):
    """Resume only a previously untried optical correction, preserving completed houses."""
    if work.get("refocusTargets"):
        return False
    eligible = set()
    independently_read = set()
    owners = {}
    for shot in sorted(work.get("shots", {}).values(), key=lambda s: s.get("order", 0)):
        key = shot.get("targetId")
        if key not in pending:
            continue
        digest = shot["read"].get("digest")
        if digest:
            owners[digest] = key
        if shot["mode"].startswith(("confirm", "alternate")):
            if shot["read"].get("marks"):
                independently_read.add(key)
            eligible.discard(key)
            if centered_detail(shot):
                eligible.add(key)
    eligible.difference_update(independently_read)
    if not eligible:
        return False
    work["refocusTargets"] = sorted(eligible)
    work["completedDoors"] = [d for d in result["doors"]
                              if (d.get("candidateId") or owners.get((d.get("reading") or {}).get("digest"))) not in eligible]
    return True


def record_view(state, key, role, pose, street, client, *, reason=None, parent=None, steering=None):
    reading = {"state": "no_image", "marks": [], "focus": [], "gates": []}
    frame = client.image(pose)
    if frame:
        suggested = (parent["read"].get("plaque") or parent.get("steeringBox")) if parent else None
        focus = reproject_plaque(suggested, parent["pose"], pose) if suggested else steering
        wide = client.cached_frame(parent["pose"]) if parent else None
        context = (wide, parent) if wide and wide[1] == parent["read"]["digest"] else None
        try:
            reading = inspect_frame(frame, pose, street, focus=focus, context=context)
        except VisionError:
            reading.update(state="vision_failed", digest=frame[1])
        if parent and reading.get("plaque"):
            projected = reproject_plaque(reading["plaque"], pose, parent["pose"])
            gate = reading.get("opening") or parent["read"].get("opening")
            on_post = gate and gate["pose"] == parent["pose"] and on_same_post(projected, suggested, gate)
            if not focus or not (overlaps(focus, reading["plaque"]) or on_post):
                reading.update(marks=[], focus=[], rejection="different_plaque")
            else:
                if not role.endswith("_centered"):
                    reread_original_detail(frame[0], reading, pose, street)
                if gate:
                    for mark in reading["marks"]:
                        mark["gate"] = {**gate, "plaqueBox": reproject_plaque(mark["box"], pose, gate["pose"])}
        # Previews are made from this frame before eviction. Opening a result must not refetch it.
        for bounds in (FULL, reading.get("plaque")):
            if bounds:
                evidence_preview(client, capture_for(pose, frame[1], bounds))
        gate = reading.get("opening")
        if gate:
            evidence_preview(client, capture_for(gate["pose"], gate["digest"], gate["box"]))
    shot = {"targetId": key, "mode": role, "pose": pose, "read": reading, "reason": reason, "side": state["side"]}
    shot.update(order=len(state["shots"]), steeringBox=steering)
    state["shots"][key + "/" + role] = shot
    return shot


def scan_row(route, row, state, client, reserve, checkpoint, frontages):
    span, side = row["span"], row["side"]
    road = route.road.geoms[span[0]]
    shots = state.setdefault("shots", {})
    state.update(side=side, initialized=True)
    aims = sorted([target for group in frontages.targets.values() for target in group], key=lambda t: t[0])
    if state.get("refocusTargets"):
        aims = [target for target in aims if target[3] in state["refocusTargets"]]
    first_stops = {key: row_camera(route, road, station, state, client, checkpoint) for station, _, _, key in aims}

    def take(key, role, pose, **kwargs):
        token = key + "/" + role
        if token not in shots:
            with count_vision_dispatches(lambda: reserve("vision")):
                record_view(state, key, role, pose, route.street, client, **kwargs)
            checkpoint()
        return shots[token]

    def read(key, role, pose, steering=None, *, reason=None):
        shot = take(key, role, pose, steering=steering, reason=reason)
        reading = shot["read"]
        if not steering and not reading.get("plaque") and reading.get("continues") in ("left", "right"):
            offset = pose["fov"] * (.34 if reading["continues"] == "right" else -.34)
            wider = make_pose(pose, pose["heading"] + offset, pose["pitch"], min(110, pose["fov"] + 10))
            shot = take(key, role + "_reframe", wider, reason="opening_clipped")
            reading = shot["read"]
        hint = reading.get("plaque") or steering
        if reading["marks"] or not hint or reading["state"] != "inspected":
            return shot
        tighter = detail_pose(shot["pose"], None, hint)
        reason = "unreadable_plaque" if reading.get("plaque") else "projected_plate"
        return take(key, role + "_detail", tighter, reason=reason, parent=shot) if tighter else shot

    for _, _, aim, key in aims:
        stop = first_stops[key]
        if not stop:
            continue
        wall = frontages.faces.get(key)
        if wall is None:
            line, _, lo, hi, _, _ = frontages.cells[key]
            at = line.interpolate(line.project(aim))
            wall = translate(substring(line, lo, hi), aim.x - at.x, aim.y - at.y)
        initial = read(key, "first", wall_pose(route, stop, wall, road))
        if not initial["read"]["marks"]:
            continue
        second = second_pose(route, road, aim, initial, state, client, checkpoint)
        if second:
            confirmation = read(key, "confirm", *second)
            if not confirmation["read"]["marks"] and confirmation["read"].get("state") == "inspected":
                alternate = second_pose(route, road, aim, initial, state, client, checkpoint,
                                        exclude=(second[0]["pano"],))
                if alternate:
                    confirmation = read(key, "alternate", *alternate, reason="unreadable_second_camera")
                correction = centered_detail(confirmation)
                if correction:
                    role = confirmation["mode"].removesuffix("_detail") + "_centered"
                    take(key, role, correction, reason="off_axis_detail", parent=confirmation)

    # Pair within an independent door's task. A neighboring task can never supply its second camera.
    rows = list(state.get("completedDoors", []))
    for _, _, _, key in aims:
        own = {k: s for k, s in shots.items() if s["targetId"] == key}
        evidence = {"shots": own, "matches": state.setdefault("matches", {})}
        with count_vision_dispatches(lambda: reserve("vision")):
            def evaluated():
                return evaluate(route, span, route.boundary, evidence, client, with_gates=False,
                                frontages=frontages, row_side=side, image_match=same_feature)[0]
            doors = evaluated()
            improved = [locate_pair_opening(own, door["literal"], state, client) for door in doors
                        if door.get("reason") in ("needs_same_gate", "needs_gate_location")]
            if any(improved):
                doors = evaluated()
        for door in doors:
            if door["status"] == "paired":
                if not frontages.owns_opening(key, door["evidence"], route.point(door)):
                    door.update(status="read", reason="entrance_outside_frontage")
                    door.pop("point", None)
                    door.pop("evidence", None)
                    door.pop("candidateId", None)
                else:
                    door["candidateId"] = key
            rows.append(door)
        checkpoint()
    return segment_report(route, span, state, rows, [])
