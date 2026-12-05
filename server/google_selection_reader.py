"""48° doorway framing and offline-first plate reads for a drawn selection."""

import math
import re
from time import monotonic

import cv2
import numpy as np
from PIL import Image, ImageOps

from address_postcodes import tokens
from entrance_review import survey_street_names
from facade_transcription import BOX_SCHEMA, CROP_SCHEMA, FOCUSED_SCHEMA, MODEL, crop_for_mark, localized_box, normalized_box, overlaps, reread_crop, valid_box, valid_opening, valid_text
from google_survey_capture import SIZE, center, gate_pixels, image_ray, make_pose, ray_pixel
from house_number_vision import RESCUE_MODEL, VisionError, ask_vision, image_input, object_schema
from local_house_ocr import NUMBER_PREFIX, READ_CONFIDENCE, ROAD_SUFFIX, _box_bounds, detected_lines, parse_street_plate, read_line, recognize_line_with_score


FIELD_OF_VIEW = 48
DETAIL_FIELD_OF_VIEW = 34
PLAQUE_MAX_FOV = 24
SLASH_PLATE = re.compile(r"([0-9]{1,8}[A-Z]?)\s*/\s*(\d{1,3})")
PRINTED_ADDRESS = re.compile(r"([0-9]{1,8}[A-Z]?)[,.\s]+((?:JALAN|JLN)\b[A-Z0-9.,\s]+)")
DOOR_AND_PLATE = object_schema({
    **FOCUSED_SCHEMA["properties"],
    "doorBox": {"anyOf": [BOX_SCHEMA, {"type": "null"}]},
    "hintIndex": {"type": ["integer", "null"]},
})
ZOOMED_PLATE = object_schema({
    **CROP_SCHEMA["properties"],
    "plaqueBox": {"anyOf": [BOX_SCHEMA, {"type": "null"}]},
    "visibility": {"type": "string", "enum": ["complete", "clipped", "obscured", "ownership_unclear", "not_found"]},
    "inscriptionComplete": {"type": "boolean"},
})


def door_outline(photo):
    """Recognize a single upright opening under the porch in the central part of the facade."""
    gray = cv2.cvtColor(np.asarray(photo), cv2.COLOR_RGB2GRAY)
    edges = cv2.Canny(cv2.GaussianBlur(gray, (5, 5), 0), 34, 100)
    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    candidates = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if not (30 <= w <= 103 and 91 <= h <= 218 and 1.85 <= h / w <= 4.1
                and 160 <= x + w / 2 <= 480 and 161 <= y <= 360 and 350 <= y + h <= 485):
            continue
        rect = cv2.approxPolyDP(contour, .028 * cv2.arcLength(contour, True), True)
        if len(rect) != 4 or cv2.contourArea(contour) < .76 * w * h:
            continue
        bounds = (x, y, x + w, y + h)
        if any(overlaps(bounds, other) for other in candidates):
            continue
        candidates.append(bounds)
    if len(candidates) == 1:
        return candidates[0]


def doorway_pose(pose, door):
    if not door:
        return pose
    heading, pitch = image_ray(pose, *center(door))
    change = abs((heading - pose["heading"] + 180) % 360 - 180)
    pitch = min(-6.5, pitch - 1.5)
    if change > 10 or (change < 2.4 and abs(pose["pitch"] - pitch) < 3):
        return pose
    return make_pose(pose, heading, pitch, pose["fov"])


def detail_pose(pose, door, plaque):
    """Recenter on the actual plaque and scale it to fill part of a new capture."""
    if plaque:
        width, height = plaque[2] - plaque[0], plaque[3] - plaque[1]
        extent = max(width, height) / SIZE
        field = round(math.degrees(2 * math.atan(math.tan(math.radians(pose["fov"] / 2)) * extent / .25)))
        field = min(PLAQUE_MAX_FOV, round(pose["fov"] * .65), max(10, field))
        heading, pitch = image_ray(pose, *center(plaque))
    elif door:
        field = min(DETAIL_FIELD_OF_VIEW, round(pose["fov"] * .72))
        heading, pitch = image_ray(pose, *center(door))
    else:
        return None
    if field < 8 or field >= pose["fov"]:
        return None
    return make_pose(pose, heading, pitch, field)


def reproject_plaque(bounds, original, zoomed):
    left, top, right, bottom = bounds
    corners = [ray_pixel(zoomed, *image_ray(original, x, y)) for x in (left, right) for y in (top, bottom)]
    if any(corner is None for corner in corners):
        return None
    xs, ys = zip(*corners, strict=True)
    inside = max(0, min(xs)), max(0, min(ys)), min(SIZE, max(xs)), min(SIZE, max(ys))
    return inside if inside[0] < inside[2] and inside[1] < inside[3] else None


def plate_text(value, street=""):
    if not isinstance(value, str):
        return None
    original = value.strip().upper()
    label = NUMBER_PREFIX.sub("", original)
    literal = valid_text(label)
    if literal or SLASH_PLATE.fullmatch(label):
        return literal or label
    printed = PRINTED_ADDRESS.fullmatch(label) if label != original else None
    if not printed or not street:
        return None
    road = tokens(street)
    printed_road = tokens(printed[2])
    if printed_road == road:
        return printed[1]
    if len(road) > 2 and road[0] == "jalan" and road[-1].isdecimal():
        # A compact Jln. 3 also needs the matching printed neighborhood.
        neighborhood = ("taman", *road[1:-1])
        if printed_road in (road + neighborhood, ("jalan", road[-1]) + neighborhood):
            return printed[1]


def demo_slash_suggestion(value, street):
    """Suggest a J prefix only when the remaining digits agree with the known Jalan."""
    literal = plate_text(value)
    slash = SLASH_PLATE.fullmatch(literal) if literal else None
    road = ROAD_SUFFIX.fullmatch(street)
    if slash and road and slash[2] in (road[1], "1" + road[1]):
        return f"{slash[1]}/J{road[1]}"


def parse_selection_plate(literal, street):
    slash = SLASH_PLATE.fullmatch(literal.strip().upper())
    for label in survey_street_names(street):
        if slash:
            road = ROAD_SUFFIX.fullmatch(label)
            if road and slash[2] == road[1]:
                return slash[1], False
        else:
            try:
                return parse_street_plate(literal, label)
            except ValueError:
                continue
    raise ValueError("the plate does not match the street")


def plate_number(literal, street):
    literal = plate_text(literal, street)
    if not literal:
        return None
    try:
        return parse_selection_plate(literal, street)
    except ValueError:
        return None


def parse_machine_plate(literal, street):
    literal = plate_text(literal, street)
    if not literal:
        raise ValueError("invalid printed plate")
    return parse_selection_plate(demo_slash_suggestion(literal, street) or literal, street)


def ocr_plates(photo, street, door=None):
    """Require the existing OCR reread and keep only one plausible plate on this frontage."""
    reads, hints = [], []
    door_x = center(door)[0] if door else SIZE / 2
    # Keep headroom above the middle of the gate so its upper rail and digits
    # are far enough from a tile edge for the OCR box check.
    for region, scale in [((0, 0, SIZE, SIZE), 1), *[((x, 150, x + 320, 570), 3) for x in (0, 160, 320)]]:
        x, y, _, _ = region
        with photo.crop(region) as crop, crop.resize((crop.width * scale, crop.height * scale), Image.Resampling.LANCZOS) as image:
            lines = detected_lines(image)
            for index, (text, score, polygon) in enumerate(lines):
                if not re.search(r"\d", text):
                    continue
                left, top, right, bottom = _box_bounds(polygon)
                if min(left, top, image.width - right, image.height - bottom) < max(3, (bottom - top) / 2):
                    continue
                bounds = (left / scale + x, top / scale + y, right / scale + x, bottom / scale + y)
                cx, cy = center(bounds)
                if not (42 <= cx <= 598 and abs(cx - door_x) <= 225 and 175 <= cy <= 532
                        and 6 <= bounds[3] - bounds[1] <= 50 and bounds[2] - bounds[0] <= 115):
                    continue
                if score >= .67 and re.fullmatch(r"[0-9A-Z .·/‐‑–—-]{1,12}", text.strip().upper()):
                    if all(not overlaps(bounds, hint) for hint in hints):
                        hints.append(bounds)
                literal = plate_text(text, street)
                if not literal or not read_line(image, lines, index, street,
                        check_color_detail=True, parse_plate=parse_machine_plate, require_literal=True):
                    continue
                if all(not (literal == value and overlaps(bounds, old)) for value, old in reads):
                    reads.append((literal, bounds))
    return (reads[0] if len(reads) == 1 else None), hints[:2]


def ocr_reading(frame, pose, street, door, accepted, *, gate_box=None):
    _, digest = frame
    literal, bounds = accepted
    suggestion = demo_slash_suggestion(literal, street)
    number, coded = plate_number(suggestion or literal, street)
    owner_door = matching_inner_door(door, bounds, gate_pixels(gate_box) if gate_box else None)
    return frame_result(pose, digest, owner_door, gate_box, number, coded, literal, bounds, "ocr", suggestion=suggestion)


def focused_ocr(photo, bounds, street, *, inscription=False, preserve_shape=False):
    """Recognize the proposed inscription directly, with color as the primary evidence."""
    left, top, right, bottom = bounds
    height = bottom - top
    if right - left < 8 or height < 6:
        return None

    def color_crop(margin, size):
        region = (max(0, left-margin), max(0, top-margin), min(SIZE, right+margin), min(SIZE, bottom+margin))
        with photo.crop(region) as crop:
            return crop.resize(size or (4 * crop.width, 4 * crop.height), Image.Resampling.LANCZOS)

    def read(margin, repeat_margin, size):
        with color_crop(margin, size) as color:
            text, primary = recognize_line_with_score(color)
            literal = plate_text(text)
            if primary < .88 or not plate_number(literal, street):
                return None
            with ImageOps.autocontrast(ImageOps.grayscale(color), cutoff=2).convert("RGB") as gray:
                auxiliary, gray_score = recognize_line_with_score(gray)
        auxiliary = plate_text(auxiliary)
        normalized = "".join(literal.split())
        if gray_score >= .86 and plate_number(auxiliary, street):
            if "".join(auxiliary.split()) == normalized:
                return literal, bounds
            return None
        if primary >= READ_CONFIDENCE:
            with color_crop(repeat_margin, size) as second_color:
                second, score = recognize_line_with_score(second_color)
            if score >= .88 and "".join((plate_text(second) or "").split()) == normalized:
                return literal, bounds

    margin = max(3, round(height * .14))
    narrow = max(1, round(height * .07))
    if preserve_shape:
        # Horizontal stretching can turn an obscured rim into a separate digit.
        return read(0, narrow, None)
    wider = max(4, round(height * .22))
    result = read(margin, wider, (360, 130))
    if not inscription or (result and len(result[0]) <= 2):
        return result
    if result and plate_number(result[0], street)[1]:
        return result
    # A localized glyph box lets us tighten the crop without guessing which
    # side holds the inscription. Try narrow padding and undistorted glyphs.
    result = result or read(narrow, margin, (360, 130)) or read(0, narrow, None)
    if result and (len(result[0]) <= 2 or plate_number(result[0], street)[1]):
        return result
    # A colored plaque can retain a faded separator in individual channels
    # after it disappears in grayscale. Verify the whole coded inscription.
    for padding in (narrow, wider):
        with color_crop(padding, (360, 130)) as color:
            text, confidence = recognize_line_with_score(color)
            full_color = plate_text(text) if confidence >= .80 else None
            channels = {}
            for channel in ("R", "G", "B"):
                with color.getchannel(channel).convert("RGB") as single_channel:
                    text, score = recognize_line_with_score(single_channel)
                literal = plate_text(text)
                if score >= .86 and plate_number(literal, street):
                    channels.setdefault(literal, []).append(score)
            if len(channels) == 1:
                literal, scores = next(iter(channels.items()))
                _, coded = plate_number(literal, street)
                rgb_agrees = full_color == literal
                strong_channels = min(scores) >= .88 and max(scores) >= READ_CONFIDENCE
                if coded and len(scores) >= 2 and (
                        rgb_agrees or (strong_channels and not plate_number(full_color, street))):
                    return literal, bounds
    return result


def find_closeup_plate(photo, street):
    """Detect and reread a single possible inscription anywhere in the close-up."""
    candidates = []
    for text, score, polygon in detected_lines(photo):
        literal = plate_text(text)
        if score < .67 or not literal:
            continue
        left, top, right, bottom = bounds = _box_bounds(polygon)
        if min(left, top, photo.width - right, photo.height - bottom) < 2:
            continue
        accepted = focused_ocr(photo, bounds, street, inscription=True)
        if accepted and "".join(accepted[0].split()) == "".join(literal.split()):
            candidates.append(accepted)
    if len(candidates) == 1:
        return candidates[0]


def retake_plaque_ocr(photo, pose, reading, street):
    """Keep a blind crop reread only where this frame's visual reader located a fixed plaque."""
    if (pose["fov"] > PLAQUE_MAX_FOV or reading.get("state") != "inspected"
            or any(reading.get(field) for field in ("marks", "unlocatedMarks", "visualCandidates"))):
        return None
    boxes = [hint["box"] for hint in reading.get("focus", [])
             if hint.get("reason") == "unreadable" and hint.get("box")]
    if boxes and (accepted := find_closeup_plate(photo, street)):
        x0, y0, x1, y1 = accepted[1]
        for left, top, right, bottom in boxes:
            # Vision can box the rim while OCR boxes the inscription. Require substantial overlap
            # with the smaller box in both dimensions, allowing for this localization error.
            width = min(x1, right) - max(x0, left)
            height = min(y1, bottom) - max(y0, top)
            if width >= min(x1-x0, right-left) * .4 and height >= min(y1-y0, bottom-top) * .4:
                return accepted
    return None


def frame_result(pose, digest, door, gate_box, number, coded, literal, bounds, reader, *, suggestion=None):
    gate = gate_reference(pose, digest, gate_box) if gate_box else None
    marks = [{"number": number, "literal": literal, "coded": coded, "angle": image_ray(pose, *center(bounds)),
              "box": list(bounds), "gate": gate, "appearance": None, "reader": reader}] if number and bounds else []
    if marks and suggestion:
        marks[0].update(literal=suggestion, rawLiteral=literal, coded=False)
    focus = [{"box": list(bounds), "gate": gate_box, "reason": "unreadable"}] if bounds and not marks else []
    return {"marks": marks, "gates": [gate_box] if gate_box else [], "focus": focus,
            "digest": digest, "state": "inspected", "door": door, "reader": reader}


def observed_literal(mark):
    return mark.get("rawLiteral") or mark.get("literal")


def gate_reference(pose, digest, gate_box):
    left, top, right, bottom = gate_pixels(gate_box)
    return {"pose": pose, "digest": digest, "box": [left, top, right, bottom],
            "heading": image_ray(pose, (left + right) / 2, bottom)[0]}


def opening_contains_plate(opening, plate):
    """Check the sides of the opening and allow the inscription to touch its upper rail."""
    if not plate:
        return False
    left, top, right, bottom = opening
    _, y = center(plate)
    return left < plate[0] < plate[2] < right and top <= y < bottom


def matching_inner_door(door, plate, gate):
    if door:
        if gate:
            x, _ = center(door)
            if gate[0] < x < gate[2] and overlaps(gate, door):
                return door
        elif opening_contains_plate(door, plate):
            return door


def review_unassigned_plate(reading, mark, pose, context, context_digest):
    reading["firstPose"] = context
    reading["unassignedPlate"] = {
        "literal": mark.get("rawLiteral", mark["literal"]), "box": mark["box"],
        "contextBox": reproject_plaque(mark["box"], pose, context), "contextDigest": context_digest,
    }


def keep_unassigned_reading(pose, reading, street):
    """Retain a legible sign when its initial crop targeted a different opening."""
    detached = reading.get("unassignedPlate")
    if reading["marks"] or not detached or not reading.get("digest"):
        return
    literal = plate_text(detached["literal"], street)
    parsed = plate_number(literal, street)
    bounds = detached["box"]
    if not parsed or not (0 <= bounds[0] < bounds[2] <= SIZE and 0 <= bounds[1] < bounds[3] <= SIZE):
        return
    number, coded = parsed
    physical = frame_result(pose, reading["digest"], None, None, number, coded, literal, bounds, reading.get("reader", "openai"))
    reading["marks"] = physical["marks"]


def blind_crop_read(photo, bounds, street, key, *, wider=False):
    crop, region = crop_for_mark(photo, bounds, wider=wider)
    with crop:
        if wider:
            # Lift detail in shaded porches while retaining the full original in the survey.
            crop_for_read = ImageOps.autocontrast(crop, cutoff=1)
        else:
            crop_for_read = crop
        try:
            check = reread_crop(crop_for_read, key, monotonic() + 25)
        except VisionError:
            return None
        finally:
            if wider:
                crop_for_read.close()
    inscription = localized_box(check, region)
    literal = plate_text(check.get("text"), street)
    if inscription and overlaps(bounds, inscription) and plate_number(literal, street):
        return literal, inscription


def vision_reading(frame, pose, street, hints, key):
    photo, digest = frame
    prompt = (
        "Inspect the centered property in the FIRST street photo. Return doorBox for its actual pedestrian "
        "entrance in the wall under the porch, behind the outer driveway gate. A window, an outer gate, and "
        "neighboring properties do not count. Use null if the inner door is hidden or ambiguous. "
        "Inspect the entire outer gate, including both gate leaves, their upper rails, and both gateposts. "
        "Raised, painted, or screwed-on digits on a gate count even without a separate rectangular plaque. "
        "Also inspect the walls and entrance behind the gate. The ground-floor address marker can be on any of these surfaces. "
        "Localize it before trying to read it. A plausible fixed plaque can trigger a closer camera shot even "
        "if its lettering is too small, faint or partly obscured. Return a tight box around the whole visible plaque "
        "or around the group of individually mounted characters, with null text when they are uncertain. Only use null for the box when "
        "there is no plausible plaque on this frontage or its ownership is ambiguous. "
        "Read the literal fixed house number only if every character is visually clear. "
        "Keep any slash, letters and street suffix that actually appear on the plate. "
        "Ignore vehicle plates, watermarks, neighbor numbers, and digits on movable rubbish bins or containers. "
        "A house marker must be fixed to the wall, gate, gatepost, or door of this property. Leave text null for unclear characters. "
        "For an unreadable physical plaque, still return its box and surface. gateBox is the whole outer gate "
        "opening, or null if its boundary is unclear. Use left, top, right, bottom on a 0–1000 scale of the "
        "FIRST full image for ALL boxes. Numbered details enlarge suspected text areas from that frame. "
        "Set hintIndex to a detail's index only if its center shows a fixed address marker on the same property; "
        "otherwise use null. Inspect these details even if the door behind the gate is hidden."
    )
    content = [{"type": "input_text", "text": prompt}, image_input(photo, SIZE, model=MODEL, lossless=True)]
    for index, hint in enumerate(hints):
        left, top, right, bottom = hint
        pad = max(8, 1.1 * (bottom - top))
        content.append({"type": "input_text", "text": f"Detail index {index}. Its central text area in the full image is {normalized_box(photo, hint)}."})
        with photo.crop((max(0, left-pad), max(0, top-pad), min(SIZE, right+pad), min(SIZE, bottom+pad))) as crop:
            with crop.resize((crop.width * 4, crop.height * 4), Image.Resampling.LANCZOS) as detail:
                content.append(image_input(detail, 640, model=MODEL, lossless=True))
    result = ask_vision(key, MODEL, "selection_door_and_plate", DOOR_AND_PLATE, content, 560, deadline=monotonic()+35)
    door = gate_pixels(result["doorBox"]) if valid_box(result["doorBox"]) else None
    gate = result["gateBox"] if valid_opening(photo, result["gateBox"]) and 5 <= result["gateBox"][0] < result["gateBox"][2] <= 995 else None
    bounds = localized_box(result, (0, 0, SIZE, SIZE))
    hint_index = result.get("hintIndex")
    # Reuse the detector box for an owned marker. A model's normalized box can
    # be off several pixels on a wide shot, even if it correctly sees the detail.
    if bounds and type(hint_index) is int and 0 <= hint_index < len(hints):
        bounds = hints[hint_index]
    accepted = focused_ocr(photo, bounds, street) if bounds else None
    literal = plate_text(result["text"], street)
    if (accepted and (literal is None or "".join(accepted[0].split()) == "".join(literal.split()))
            and (not gate or opening_contains_plate(gate_pixels(gate), accepted[1]))):
        reading = ocr_reading(frame, pose, street, door, accepted, gate_box=gate)
        if door and not reading.get("door"):
            reading["visibleDoor"] = door
        reading["cropStage"] = "located_frontage"
        return reading
    # Independently transcribe the original pixels without giving the second reader any number.
    # Keep a legible plate on the photo even when the door relationship still needs review.
    parsed = plate_number(literal, street)
    if bounds and parsed and not accepted and key:
        check = blind_crop_read(photo, bounds, street, key)
        if check and check[0] == literal:
            inscription = check[1]
            inside = gate and opening_contains_plate(gate_pixels(gate), inscription)
            owned = matching_inner_door(door, inscription, gate_pixels(gate) if inside else None)
            reading = frame_result(pose, digest, owned, gate if inside else None, *parsed, literal, inscription, "openai")
            reading["cropStage"] = "blind_wide_crop"
            if not owned:
                reading["visibleDoor"] = door
                review_unassigned_plate(reading, reading["marks"][0], pose, pose, digest)
            return reading
    return frame_result(pose, digest, door, gate, None, False, literal, bounds, "openai")


def read_zoomed_plate(frame, pose, street, target, context, key, *, inscription=None):
    photo, digest = frame
    accepted = focused_ocr(photo, inscription or target, street)
    if accepted:
        reading = ocr_reading(frame, pose, street, None, accepted)
        reading["cropStage"] = "before_vision"
        return reading
    left, top, right, bottom = target
    width, height = right - left, bottom - top

    def around(fraction, minimum):
        x_pad, y_pad = max(minimum, fraction * width), max(minimum, fraction * height)
        return max(0, left-x_pad), max(0, top-y_pad), min(SIZE, right+x_pad), min(SIZE, bottom+y_pad)

    accepted, _ = ocr_plates(photo, street)
    if accepted and overlaps(target, accepted[1]):
        return ocr_reading(frame, pose, street, None, accepted)
    found = find_closeup_plate(photo, street)
    if found:
        reading = ocr_reading(frame, pose, street, None, found)
        reading["cropStage"] = "located_closeup"
        reading["detail"] = {"visibility": "complete", "plaque": found[1], "inscription": found[1],
                             "reason": "read", "relocated": not overlaps(target, found[1])}
        return reading
    region = around(.85, SIZE * .24)
    prompt = (
        "The first image shows the frontage. Search the entire SECOND image, a new close-up of part of that frontage. "
        "The final color and grayscale crops show the expected area, but the plaque can be elsewhere in the close-up. "
        "Trace the individual raised or painted glyphs inside the inscription field before transcribing. "
        "Check the left and right ends of the inscription field against its rim. A straight bar on the rim, a separator "
        "attached to the decorative frame, or a symmetrical pair of border bars is decoration. Treat a vertical stroke "
        "as a digit only when you can see that it stands apart from the framing on the same line as the other glyphs. "
        "Transcribe only visually supported characters, with the tight box covering the characters and excluding the rim. "
        "Preserve all digits, letters and separators printed on the plaque. If the full inscription remains ambiguous, return null text. "
        "Return plaqueBox for the whole visible plate and box for the visible characters separately. Report whether the plate "
        "is complete, cut by the edge of the frame, obscured by an object, of unclear ownership, or not found. A fully visible "
        "but blurry plate is complete. Separately set inscriptionComplete only when all written characters can be read. "
        "An obstruction of the decorative border alone does not make the inscription incomplete. "
        "Use the SECOND full image, the street-view close-up, on a 0–1000 scale for both boxes. "
        "The color and grayscale crops are only reading aids. Return a plate box even when the writing cannot be read. "
        "Ignore signs belonging to another house, vehicles, movable rubbish bins, temporary objects and watermarks."
    )
    with photo.crop(region) as crop, crop.resize((crop.width * 3, crop.height * 3), Image.Resampling.LANCZOS) as enlarged:
        gray = ImageOps.autocontrast(ImageOps.grayscale(enlarged), cutoff=2)
        content = [{"type": "input_text", "text": prompt}, image_input(context, SIZE, model=RESCUE_MODEL),
                   image_input(photo, SIZE, model=RESCUE_MODEL, lossless=True),
                   image_input(enlarged, 920, model=RESCUE_MODEL, lossless=True),
                   image_input(gray, 920, model=RESCUE_MODEL, lossless=True)]
        result = ask_vision(key, RESCUE_MODEL, "zoomed_fixed_plate", ZOOMED_PLATE, content, 500,
                            deadline=monotonic()+40, reasoning="medium")
    bounds = localized_box(result, (0, 0, SIZE, SIZE))
    complete = result["inscriptionComplete"] and result["visibility"] not in ("ownership_unclear", "not_found")
    plaque = gate_pixels(result["plaqueBox"]) if valid_box(result["plaqueBox"]) else None
    on_target = bool(plaque and overlaps(target, plaque))
    text = result["text"]
    literal = plate_text(text, street)
    suggestion = demo_slash_suggestion(literal, street)
    number, coded = plate_number(suggestion or literal, street) or (None, False)
    if not (plaque and bounds and overlaps(plaque, bounds)):
        bounds = None
    accepted = (focused_ocr(photo, bounds, street, inscription=True, preserve_shape=result["visibility"] == "obscured")
                if bounds and (complete or result["visibility"] == "complete") else None)
    if accepted:
        reading = ocr_reading(frame, pose, street, None, accepted)
        reading["cropStage"] = "located_closeup"
        reading["detail"] = {"visibility": result["visibility"], "plaque": plaque,
                             "inscription": bounds, "reason": "read", "relocated": not on_target}
        return reading
    reread = False
    if key and bounds and plaque and not number and result["visibility"] == "complete":
        first = blind_crop_read(photo, bounds, street, key, wider=True)
        second = blind_crop_read(photo, bounds, street, key) if first else None
        if second and first[0] == second[0] and overlaps(first[1], second[1]):
            literal, bounds = second
            number, coded = plate_number(literal, street)
            suggestion = None
            complete = reread = True
    if not (complete and bounds):
        number, coded = None, False
    reading = frame_result(pose, digest, None, None, number, coded, literal, bounds or plaque or target,
                           "openai", suggestion=suggestion)
    if reread:
        reading["cropStage"] = "blind_detail_crops"
    reading["detail"] = {"visibility": result["visibility"], "plaque": plaque, "inscription": bounds,
                         "relocated": bool(plaque and not on_target),
                         "reason": ("format_inferred" if reading["marks"] and suggestion else "read" if reading["marks"]
                                    else "format_rejected" if complete and bounds and result["text"] and not number
                                    else "unclear_characters" if result["visibility"] == "complete" and plaque
                                    else result["visibility"])}
    if isinstance(text, str) and (reading["detail"]["reason"] == "format_rejected" or (reading["marks"] and literal != text.strip().upper())):
        reading["detail"]["rawText"] = text[:64]
    return reading


def recovery_pose(pose, wide, expected, detail):
    """Choose one corrective capture from the actual close-up instead of repeating the original aim."""
    plaque = detail["plaque"]
    visibility = detail["visibility"]
    if visibility == "obscured":
        return None, None
    edge = plaque and min(plaque[0], plaque[1], SIZE-plaque[2], SIZE-plaque[3]) < .035 * SIZE
    if visibility in ("clipped", "ownership_unclear", "not_found") or edge:
        field = min(round(wide["fov"] * .8), round(pose["fov"] * 1.6))
        if field <= pose["fov"]:
            return None, None
        heading, pitch = image_ray(pose, *center(plaque or expected))
        return "widen", make_pose(pose, heading, pitch, field)
    if not plaque:
        return None, None
    x, y = center(plaque)
    if max(abs(x-SIZE/2), abs(y-SIZE/2)) >= .075 * SIZE:
        heading, pitch = image_ray(pose, x, y)
        return "recenter", make_pose(pose, heading, pitch, pose["fov"])
    if detail["reason"] == "format_rejected":
        return None, None
    text = detail["inscription"] or plaque
    if text[2]-text[0] < .15 * SIZE:
        close = detail_pose(pose, None, plaque)
        if close and close["fov"] >= 10:
            return "zoom", close
    return None, None


def read_plate_closeup(client, pose, wide, wide_frame, street, plaque, key, *, gate_box=None,
                       max_recovery=2):
    """Use the same reframe logic for selection and street-survey captures."""
    target = reproject_plaque(plaque, wide, pose)
    frame = client.image(pose) if target else None
    if not frame:
        return pose, None
    reading = read_zoomed_plate(frame, pose, street, target, wide_frame[0], key)
    relocated = bool((reading.get("detail") or {}).get("relocated"))
    for attempt in range(max_recovery):
        detail = reading.get("detail")
        vision_only = detail and detail["inscription"] and reading["reader"] == "openai" and reading["marks"]
        if not detail or (reading["marks"] and not vision_only):
            break
        if attempt and (not relocated or reading["marks"] or not detail["plaque"]):
            break
        ambiguous = vision_only and (detail["visibility"] == "obscured" or detail["reason"] == "format_inferred")
        if ambiguous:
            # A partly obscured border or an inferred separator is a lead for another shot.
            heading, pitch = image_ray(pose, *center(detail["inscription"]))
            action, retry = "recenter_inscription", make_pose(pose, heading, pitch, 10)
        else:
            action, retry = recovery_pose(pose, wide, target, detail)
        if retry and retry != pose:
            projected = reproject_plaque(detail["plaque"] or target, pose, retry)
            retried_frame = client.image(retry) if projected else None
            if retried_frame:
                previous = {"pose": pose, "digest": reading["digest"], "detail": detail}
                inscription = reproject_plaque(detail["inscription"], pose, retry) if detail.get("inscription") else None
                second = read_zoomed_plate(retried_frame, retry, street, projected, wide_frame[0], key,
                                           inscription=None if vision_only else inscription)
                before = reading["marks"][0] if vision_only else None
                after = second["marks"][0] if second["marks"] else None
                if before and after and second["reader"] != "ocr" and (
                        (after.get("rawLiteral") or after["literal"]) != (before.get("rawLiteral") or before["literal"])):
                    # Keep a lead for review when neither of the two framings settles the read.
                    second["marks"] = []
                    second["focus"] = [{"box": list(inscription or projected), "gate": None, "reason": "unclear_characters"}]
                    if second.get("detail"):
                        second["detail"]["reason"] = "unclear_characters"
                if before and not ambiguous and not after:
                    break
                reading, pose = second, retry
                relocated = relocated or bool((second.get("detail") or {}).get("relocated"))
                reading["reframe"] = {"action": action, "from": previous}
                continue
        break
    reading["initialPlaque"] = plaque
    reading["firstPose"] = wide
    if reading["marks"]:
        mark = reading["marks"][0]
        wide_box = reproject_plaque(mark["box"], pose, wide)
        gate = gate_reference(wide, wide_frame[1], gate_box) if gate_box else None
        if (gate and opening_contains_plate(gate["box"], wide_box)
                and (not relocated or gate["box"][0] < SIZE / 2 < gate["box"][2])):
            mark["gate"] = gate
        else:
            review_unassigned_plate(reading, mark, pose, wide, wide_frame[1])
            if relocated or gate:
                # An off-target plaque or a conflicting gate cannot supply a mapped candidate.
                reading["marks"] = []
                reading["focus"] = [{"box": mark["box"], "gate": None, "reason": "ownership_unclear"}]
    if relocated and reading.get("detail"):
        reading["detail"]["relocated"] = True
    return pose, reading


def read_selection_view(client, pose, street, key, *, on_wide=None, wide_first=False, verify_context=False, saved_wide=None):
    """Read the full frontage before any optional close-up of its inner door."""
    frame = client.image(pose)
    if saved_wide is not None:
        same_frame = frame and frame[1] == saved_wide["digest"]
        if not same_frame:
            saved_wide["detailState"] = "imagery_changed" if frame else "no_image"
        if on_wide:
            on_wide(pose, saved_wide)
        if not same_frame or saved_wide["marks"]:
            return pose, saved_wide
        return read_selection_detail(client, pose, frame, street, key, saved_wide,
                                     door_outline(frame[0]), wide_first)
    if not frame:
        return pose, {"state": "no_image", "marks": [], "focus": [], "gates": []}
    door = door_outline(frame[0])
    updated = doorway_pose(pose, door)
    if updated != pose:
        replacement = client.image(updated)
        if replacement:
            pose, frame = updated, replacement
            door = door_outline(frame[0])
    accepted, hints = ocr_plates(frame[0], street, door)
    # A local rectangular contour can guide the wide camera but can also be a window or a gate.
    ocr_door = None if wide_first and verify_context else door
    uncertain = (ocr_reading(frame, pose, street, ocr_door, accepted) if accepted else
                 vision_reading(frame, pose, street, hints, key))
    if accepted and verify_context and key and not uncertain.get("door"):
        # Ask about the wide frame without supplying an expected number. Keep the OCR literal
        # when ownership is uncertain so it can still be reviewed at its original photo URL.
        try:
            context = vision_reading(frame, pose, street, [accepted[1], *hints[:1]], key)
        except VisionError:
            uncertain["state"] = "partial"
        else:
            if any(observed_literal(m) == accepted[0] and overlaps(m["box"], accepted[1]) and m.get("gate")
                   for m in context["marks"]) and context.get("door"):
                uncertain = context
            elif visible := context.get("door") or context.get("visibleDoor"):
                uncertain["visibleDoor"] = visible
    if uncertain["marks"]:
        mark = uncertain["marks"][0]
        if not mark["gate"] and not uncertain["door"]:
            review_unassigned_plate(uncertain, mark, pose, pose, frame[1])
    if on_wide:
        on_wide(pose, uncertain)
    if uncertain["marks"]:
        return pose, uncertain
    return read_selection_detail(client, pose, frame, street, key, uncertain, door, wide_first)


def read_selection_detail(client, pose, frame, street, key, uncertain, door, wide_first):
    inner_door = uncertain.get("door") or uncertain.get("visibleDoor")
    if wide_first and not inner_door:
        return pose, uncertain
    plaque = next((hint["box"] for hint in uncertain["focus"]), None)
    door = inner_door or door
    tighter = detail_pose(pose, door, plaque)
    if not tighter:
        return pose, uncertain
    if plaque:
        gate_box = next(iter(uncertain["gates"]), None)
        tighter, reading = read_plate_closeup(client, tighter, pose, frame, street, plaque, key,
                                              gate_box=gate_box, max_recovery=0 if wide_first else 2)
        if reading is None:
            return pose, uncertain
        if reading["marks"]:
            mark = reading["marks"][0]
            projected = reproject_plaque(mark["box"], tighter, pose)
            gate = mark["gate"]["box"] if mark["gate"] else None
            inner_door = matching_inner_door(door, projected, gate)
            if inner_door:
                reading["contextDoor"] = {"pose": pose, "digest": frame[1], "bounds": inner_door}
                reading.pop("unassignedPlate", None)
    else:
        replacement = client.image(tighter)
        if not replacement:
            return pose, uncertain
        door = door_outline(replacement[0])
        accepted, hints = ocr_plates(replacement[0], street, door)
        reading = (ocr_reading(replacement, tighter, street, door, accepted) if accepted else
                   vision_reading(replacement, tighter, street, hints, key))
        if reading["marks"] and not reading["door"] and not reading["marks"][0]["gate"]:
            review_unassigned_plate(reading, reading["marks"][0], tighter, pose, frame[1])
    reading["firstPose"] = pose
    return tighter, reading
