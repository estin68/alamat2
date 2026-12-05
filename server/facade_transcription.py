"""Blind transcription of address plates from an original facade image."""
import json
import re
from time import monotonic

from PIL import Image, ImageOps

from facade_profile import APPEARANCE_PROMPT, APPEARANCE_SCHEMA, clean_appearance
from house_number_vision import VisionError, ask_vision, image_input, object_schema
from local_house_ocr import detected_boxes, recognize_line

MODEL = "gpt-5.4"
PLATE = re.compile(r"[0-9]{1,8}[A-Z]?(?:\s*[.·/‐‑–—-]\s*J\s*\d{1,3})?", re.I)
SURFACES = ("plaque", "pillar", "wall", "door", "gate", "mailbox", "other")
BOX_SCHEMA = {"type": "array", "minItems": 4, "maxItems": 4, "items": {"type": "integer"}}
MARK_SCHEMA = object_schema({"marks": {"type": "array", "maxItems": 8, "items": object_schema({
    "text": {"type": "string"}, "surface": {"type": "string", "enum": list(SURFACES)},
    "view": {"type": "string"}, "box": BOX_SCHEMA,
    "appearance": {"anyOf": [APPEARANCE_SCHEMA, {"type": "null"}]},
})}})
CROP_SCHEMA = object_schema({"text": {"type": ["string", "null"]},
                             "surface": {"type": "string", "enum": list(SURFACES)},
                             "box": {"anyOf": [BOX_SCHEMA, {"type": "null"}]}})
FRONTAGE_SCHEMA = object_schema({
    "marks": {**MARK_SCHEMA["properties"]["marks"], "items": object_schema({
        **MARK_SCHEMA["properties"]["marks"]["items"]["properties"],
        "text": {"type": ["string", "null"]},
        "entranceIndex": {"type": ["integer", "null"]},
    })},
    "entrances": {"type": "array", "maxItems": 12, "items": BOX_SCHEMA},
})
FOCUSED_SCHEMA = object_schema({**CROP_SCHEMA["properties"], "gateBox": {"anyOf": [BOX_SCHEMA, {"type": "null"}]}})
SCAN_PROMPT = (
    "Locate and transcribe physical address plates. Use the entire image for context and inspect the edge tiles. "
    "Keep the visible digits, letters and punctuation. Skip graffiti, watermarks, license plates and detached objects. "
    "Return the image label and a tight bounding box around the plate, as left, top, right, bottom on a 0 to 1000 scale. "
    "The label identifies the view, never the physical surface. Return no marks for unreadable signs."
) + " " + APPEARANCE_PROMPT
CROP_PROMPT = (
    "These color and grayscale images are crops of the same facade region. Transcribe the fixed address plate, "
    "keeping literal letters and punctuation. Ignore graffiti, watermarks and vehicle plates. "
    "Give a tight box around the characters as left, top, right, bottom on a 0 to 1000 scale of this crop. "
    "Set text and box to null if the fixed plate is unreadable or multiple plates are visible."
)


def valid_text(value):
    return value.strip().upper() if isinstance(value, str) and PLATE.fullmatch(value.strip()) else None


def valid_box(box):
    return (isinstance(box, (list, tuple)) and len(box) == 4
            and all(type(value) is int and 0 <= value <= 1000 for value in box)
            and box[0] < box[2] and box[1] < box[3])


def localized_box(reading, bounds):
    box = reading.get("box")
    if not valid_box(box) or reading.get("surface") not in SURFACES[:-1]:
        return None
    left, top, right, bottom = bounds
    return (left + box[0] * (right - left) / 1000, top + box[1] * (bottom - top) / 1000,
            left + box[2] * (right - left) / 1000, top + box[3] * (bottom - top) / 1000)


def overlaps(first, second):
    return max(first[0], second[0]) < min(first[2], second[2]) and max(first[1], second[1]) < min(first[3], second[3])


def facade_tiles(photo):
    width, height = photo.size
    return {
        "full": (0, photo), "left": (0, photo.crop((0, 0, width * 2 // 5, height))),
        "center": (width * 3 // 10, photo.crop((width * 3 // 10, 0, width * 7 // 10, height))),
        "right": (width * 3 // 5, photo.crop((width * 3 // 5, 0, width, height))),
    }


def candidate_marks(marks, tiles, *, with_entrance=False):
    found = []
    for item in marks:
        text = valid_text(item.get("text"))
        view = item.get("view")
        box = item.get("box", [])
        if (not text and (not with_entrance or item.get("text") is not None)
                or view not in tiles or not valid_box(box)):
            continue
        left, top, right, bottom = box
        offset, tile = tiles[view]
        found.append({
            "text": text, "surface": item["surface"], "view": view, "appearance": clean_appearance(item.get("appearance")),
            **({"entranceIndex": item.get("entranceIndex")} if with_entrance else {}),
            "box": (offset + left * tile.width / 1000, top * tile.height / 1000,
                    offset + right * tile.width / 1000, bottom * tile.height / 1000),
        })
    return sorted(found, key=lambda item: item["view"] == "full")


def crop_for_mark(photo, box, *, wider=False):
    left, top, right, bottom = box
    width, height = photo.size
    # Scene boxes can miss tiny plates by dozens of pixels. Retain context in both axes.
    horizontal = max(24, width * (.09 if wider else .035), (right - left) * .85)
    vertical = max(32, height * .12, (bottom - top) * 1.5)
    bounds = (max(0, int(left - horizontal)), max(0, int(top - vertical)),
              min(width, round(right + horizontal)), min(height, round(bottom + vertical)))
    crop = photo.crop(bounds)
    factor = max(1, min(4, 1200 / max(crop.size)))
    return crop.resize(tuple(round(value * factor) for value in crop.size), Image.Resampling.LANCZOS), bounds


def crop_content(crop, model):
    gray = ImageOps.autocontrast(ImageOps.grayscale(crop), cutoff=1).convert("RGB")
    return [{"type": "input_text", "text": CROP_PROMPT}, image_input(crop, 1600, model=model),
            image_input(gray, 1600, model=model)]


def reread_crop(crop, key, deadline):
    return ask_vision(key, MODEL, "facade_mark_crop", CROP_SCHEMA, crop_content(crop, MODEL), 180, deadline=deadline)


def scan_content(tiles, model):
    content = [{"type": "input_text", "text": SCAN_PROMPT}]
    for name, (_, view) in tiles.items():
        content.extend(({"type": "input_text", "text": name}, image_input(view, 2048, model=model)))
    return content


def plate_boxes(tiles):
    width, height = tiles["full"][1].size
    boxes = []
    for offset, tile in reversed(tiles.values()):
        for left, top, right, bottom in detected_boxes(tile):
            if (right - left < 5 or bottom - top < 4 or right - left > width * .2 or bottom - top > height * .13
                    or min(left, top, tile.width - right, tile.height - bottom) < 2):
                continue
            box = (left + offset, top, right + offset, bottom)
            if not any(overlaps(box, other) for other in boxes):
                boxes.append(box)
    return boxes[:12]


def normalized_box(photo, box):
    return [round(value * 1000 / dimension) for value, dimension in zip(box, photo.size * 2)]


def valid_opening(photo, box):
    return valid_box(box) and (box[2] - box[0]) * photo.width >= .22 * (box[3] - box[1]) * photo.height


def read_focused_plate(photo, key, deadline, count_request, box, hints, *, enhance=False, normalize=valid_text):
    x0, y0, x1, y1 = box
    pad = max(4, round((y1 - y0) * .65))
    bounds = (max(0, round(x0) - pad), max(0, round(y0) - pad),
              min(photo.width, round(x1) + pad), min(photo.height, round(y1) + pad))
    isolated = box in hints and not any(other != box and overlaps(other, bounds) for other in hints)
    content = [{"type": "input_text", "text": (
        "The first image is the full frontage. The next image enlarges one region. In the full image the region "
        f"is at {normalized_box(photo, box)}. Coordinates are left, top, right, bottom on a 0 to 1000 scale. "
        "Use the full scene to determine whether the enlarged region contains a physical, fixed house-number "
        "marker. Reject transparent provider watermarks, vehicle plates, graffiti and detached objects. "
        "Read only the fixed mark at the center of the enlarged region. Follow all letters, digits and punctuation "
        "without filling in missing characters. If more than one mark could be the one at the center, return null. Return null "
        "text when any part is unclear. A real marker with unreadable text should still have a physical surface "
        "and a box. Return the tight plate box on the enlarged image. In gateBox, tightly surround the entire "
        "actual opening that belongs to the plate, from jamb to jamb and header to ground, in the full image. "
        "A closed roller shutter can be the opening. Never outline a pillar, wall strip or door frame alone. "
        "Return null gateBox if the opening is out of frame or ownership is unclear. "
        "For non-physical text return surface other and null text and boxes."
    )}, image_input(photo, 1400, model=MODEL)]
    with photo.crop(bounds) as original:
        factor = max(1, min(6, 850 / max(original.size)))
        with original.resize(tuple(round(length * factor) for length in original.size), Image.Resampling.LANCZOS) as crop:
            content.append(image_input(crop, 1200, model=MODEL, lossless=True))
            if enhance:
                with ImageOps.grayscale(crop) as gray:
                    content.append(image_input(ImageOps.autocontrast(gray, cutoff=1), 1200, model=MODEL, lossless=True))
    count_request()
    result = ask_vision(key, MODEL, "frontage_plate_detail", FOCUSED_SCHEMA, content, 230, deadline=deadline)
    located = localized_box(result, bounds)
    literal = normalize(result["text"])
    if located is None:
        return None
    if not overlaps(box, located):
        if not isolated or literal is None:
            return None
        # Confirm the complete inscription on the detector pixels before using that region as a fallback.
        with photo.crop(box) as detector_crop:
            if normalize(recognize_line(detector_crop)) != literal:
                return None
    gate = result.get("gateBox")
    if not valid_opening(photo, gate):
        gate = None
    return {"text": literal, "box": box if isolated else located, "gate": gate, "surface": result["surface"]}


def single_mark(candidates):
    if not candidates:
        return None
    lead = candidates[0]
    # Every overlapping tile must refer to the same physical region and text.
    boxes = [mark["box"] for mark in candidates]
    if (any(mark["text"] != lead["text"] for mark in candidates)
            or max(box[0] for box in boxes) >= min(box[2] for box in boxes)
            or max(box[1] for box in boxes) >= min(box[3] for box in boxes)):
        return None
    return {**lead, "box": (min(box[0] for box in boxes), min(box[1] for box in boxes),
                            max(box[2] for box in boxes), max(box[3] for box in boxes))}


def blind_transcribe(photo, key, *, deadline=None, include_conflicts=False):
    deadline = deadline if deadline is not None else monotonic() + 20
    tiles = facade_tiles(photo)
    result = ask_vision(key, MODEL, "facade_mark_scan", MARK_SCHEMA, scan_content(tiles, MODEL), 2300, deadline=deadline)
    candidates = candidate_marks(result["marks"], tiles)
    lead = single_mark(candidates)
    if not lead:
        if include_conflicts and candidates:
            first = candidates[0]
            for other in candidates[1:]:
                if other["text"] != first["text"] and overlaps(first["box"], other["box"]):
                    return {**first, "secondRead": other["text"], "agrees": False}
        if not candidates and monotonic() + 3 < deadline:
            hints = plate_boxes(tiles)
            if hints:
                result = read_frontage(photo, key, deadline, lambda: None, hints=hints)
                if result["complete"] and len(result["plates"]) == 1 and monotonic() < deadline:
                    mark = result["plates"][0]
                    crop, bounds = crop_for_mark(photo, mark["box"])
                    second = reread_crop(crop, key, deadline)
                    box = localized_box(second, bounds)
                    literal = valid_text(second["text"])
                    agrees = literal == mark["text"] and box is not None and overlaps(box, mark["box"])
                    return {**mark, "secondRead": literal, "agrees": agrees, "crop": crop}
        return None
    crop, bounds = crop_for_mark(photo, lead["box"])
    expanded_crop = False
    try:
        second = reread_crop(crop, key, deadline)
        if second["text"] is None and monotonic() + 3 < deadline:
            expanded, expanded_bounds = crop_for_mark(photo, lead["box"], wider=True)
            second = reread_crop(expanded, key, deadline)
            if second["text"]:
                crop = expanded
                bounds = expanded_bounds
                expanded_crop = True
    except VisionError:
        second = {"text": None, "surface": "other"}
    reread = valid_text(second["text"])
    box = localized_box(second, bounds)
    agrees = reread == lead["text"] and box is not None
    appearance = None
    if agrees:
        appearance = next((candidate["appearance"] for candidate in candidates
                           if candidate["appearance"] and overlaps(candidate["box"], box)), None)
    return {"text": lead["text"], "secondRead": reread, "agrees": agrees,
            "surface": second["surface"] if agrees else lead["surface"], "box": box if agrees else lead["box"], "crop": crop,
            **({"expandedCrop": True} if expanded_crop else {}),
            **({"appearance": appearance} if appearance else {})}


def read_frontage(photo, key, deadline, count_request, *, hints=None):
    """Independently reread the fixed plates on a frame with several doors."""
    tiles = facade_tiles(photo)
    if hints is None:
        hints = plate_boxes(tiles)
    content = scan_content(tiles, MODEL)
    content[0]["text"] = (
        "Locate fixed house-number plates using the full image and the detail tiles. Use the full image's coordinate "
        "system for every box and set view to full. Record clear text literally, or return a box and null text for a "
        "plausible plate with unreadable characters. All boxes use left, top, right, bottom on a 0 to 1000 scale. "
        "Skip graffiti, watermarks, license plates and detached objects. " + APPEARANCE_PROMPT
    )
    content[0]["text"] += (
        " Report separate fixed address plates on each frontage, including neighboring doors. "
        "Only use marks attached to those premises. Return entrances as full-image boxes around the "
        "actual street-facing door, gate, or shop shutter opening. Pillars, door trim and walls are not entrances. "
        "A gate and the door behind it are one entrance. "
        "For each plate set entranceIndex to the zero-based entry in entrances belonging to that exact address. "
        "Use null if the link is unclear, the entrance is outside the image, or the plate is shared by multiple doors. "
        "Exclude windows, passages to the rear, and uncertain entrances. Do not guess any text. "
        f"The local detector suggested these full-image regions {json.dumps([normalized_box(photo, box) for box in hints])}. "
        "They may include unrelated text, such as a watermark. Check their physical surroundings and inspect other likely plates too."
    )
    count_request()
    scene = ask_vision(key, MODEL, "survey_frontage", FRONTAGE_SCHEMA, content, 3800, deadline=deadline)
    groups = []
    entrances = [entrance if valid_opening(photo, entrance) else None for entrance in scene["entrances"]]
    for candidate in candidate_marks(scene["marks"], tiles, with_entrance=True):
        if candidate["surface"] == "other":
            continue
        overlapping = [group for group in groups if any(overlaps(item["box"], candidate["box"]) for item in group)]
        if overlapping:
            group = [candidate, *(item for group in overlapping for item in group)]
            groups = [item for item in groups if item not in overlapping]
            groups.append(group)
        else:
            groups.append([candidate])
    # Probe OCR regions that the scene pass missed, without exposing any OCR transcription.
    missing = [box for box in hints if not any(overlaps(box, item["box"]) for group in groups for item in group)]
    reads, focus = [], []
    complete = True
    for group in groups + [[{"box": box, "text": None}] for box in missing]:
        known = {item["text"] for item in group if item["text"]}
        lead = next((item for item in group if item["text"]), group[0])
        assignments = {item.get("entranceIndex") for item in group if type(item.get("entranceIndex")) is int}
        index = next(iter(assignments)) if len(assignments) == 1 else None
        owner = entrances[index] if index is not None and 0 <= index < len(entrances) else None
        if len(known) > 1 or len(assignments) > 1:
            focus.append({"box": lead["box"], "reason": "conflict"})
            continue
        if monotonic() >= deadline:
            complete = False
            continue
        try:
            nearby = [hint for hint in hints if overlaps(hint, lead["box"])]
            aimed = nearby[0] if len(nearby) == 1 else lead["box"]
            second = read_focused_plate(photo, key, deadline, count_request, aimed, hints)
            if second and not second["text"] and monotonic() + 3 < deadline:
                retry = read_focused_plate(photo, key, deadline, count_request, second["box"], hints, enhance=True)
                if retry and retry["text"]:
                    second = retry
        except VisionError:
            complete = False
            continue
        if not second:
            if "surface" in lead:
                focus.append({"box": lead["box"], "reason": "unreadable", **({"gate": owner} if owner else {})})
            continue
        if not second["text"] or known and second["text"] not in known:
            focus.append({"box": second["box"], "reason": "conflict" if second["text"] else "unreadable",
                          **({"gate": owner} if owner and not second["text"] else {})})
            continue
        if owner and second["gate"] and not overlaps(owner, second["gate"]):
            second["gate"] = None
        appearance = lead.get("appearance") if owner and second["gate"] else None
        reads.append({**second, "appearance": appearance})
    return {
        "plates": reads,
        "focus": focus,
        "complete": complete,
        "entrances": [box for box in entrances if box is not None],
    }
