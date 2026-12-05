"""Read one facade frame in memory and return only an unambiguous inscription crop."""
import os
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from math import ceil
from time import monotonic

import cv2
import numpy as np
from PIL import Image, ImageOps

from facade_transcription import CROP_SCHEMA, MODEL, blind_transcribe, localized_box, valid_box, valid_text
from house_number_vision import RESCUE_MODEL, VisionError, ask_vision, image_input, jpeg_data, object_schema, open_photo
from local_house_ocr import _reader, find_facade_numbers, parse_street_plate

PLATE_SURFACES = {"plaque", "pillar", "wall", "door", "gate", "mailbox"}
TRANSCRIPTION = object_schema({"text": {"type": ["string", "null"]}})
PLAQUE_LOCATION = object_schema({"box": {"type": ["array", "null"], "items": {"type": "integer"}}})


def demo_vision_enabled():
    return os.environ.get("ALAMAT_DEMO_STREET_VISION") == "1" and bool(os.environ.get("OPENAI_API_KEY", "").strip())


def read_street_frame(payload):
    if (not isinstance(payload, dict) or not {"image", "street"} <= set(payload) <= {"image", "street", "enhance", "vision"}
            or any(type(payload.get(option, False)) is not bool for option in ("enhance", "vision"))):
        raise ValueError("Send the image, street name and optional reader settings.")
    street = payload["street"]
    if not isinstance(street, str) or not 1 <= len(street) <= 180:
        raise ValueError("Invalid street.")
    with open_photo(payload["image"], max_pixels=1_640_000) as image:
        if payload.get("vision"):
            return read_vision_frame(image, street, tight=payload.get("enhance", False)) if demo_vision_enabled() else {"status": "vision_disabled"}
        if _reader() is None:
            return {"status": "unavailable"}
        return read_frame_pixels(image, street, enhance=payload.get("enhance", False))


def read_frame_pixels(image, street, *, enhance=False):
    width, height = image.size
    # Keep provider attribution at the bottom of the frame out of the OCR input.
    usable_height = height - max(18, ceil(height * .04))
    if width < 80 or usable_height < 60:
        return {"status": "unreadable"}
    tile_width = round(width * .6)
    regions = [(0, 0, width, usable_height)]
    for left in (0, width - tile_width):
        regions.append((left, 0, left + tile_width, usable_height))
    marks = []
    def inspect(source):
        for left, top, right, bottom in regions:
            with source.crop((left, top, right, bottom)) as region:
                scale = min(3, 1000 / region.width)
                with region.resize((round(region.width * scale), round(region.height * scale)), Image.Resampling.LANCZOS) as view:
                    found = list(find_facade_numbers(view, street, check_color_detail=True))
                for number, (x0, y0, x1, y1), _, literal in found:
                    margin = max(3, (y1 - y0) * .4)
                    if min(x0, y0, round(region.width * scale) - x1, round(region.height * scale) - y1) < margin:
                        continue
                    box = (left + x0 / scale, top + y0 / scale, left + x1 / scale, top + y1 / scale)
                    if any(value == number and min(b[2], box[2]) > max(b[0], box[0])
                           and min(b[3], box[3]) > max(b[1], box[1]) for value, _, b in marks):
                        continue
                    marks.append((number, literal, box))
                    if len(marks) > 1:
                        return

    inspect(image)
    if enhance and not marks:
        with ImageOps.grayscale(image) as gray:
            values = cv2.createCLAHE(clipLimit=3, tileGridSize=(8, 8)).apply(np.asarray(gray))
            with Image.fromarray(values).convert("RGB") as contrasted:
                inspect(contrasted)
    if len(marks) > 1:
        return {"status": "ambiguous"}
    if not marks:
        return {"status": "unreadable"}
    number, literal, (x0, y0, x1, y1) = marks[0]
    return plate_detail(image, number, literal, (x0, y0, x1, y1), usable_height)


def read_vision_frame(image, street, *, tight=False):
    width, height = image.size
    evidence = {"reader": "openai", "viewImage": jpeg_data(image, 640)}
    # Remove sky and lower-edge attribution from the small input area. Keep original pixels for the evidence crop.
    top, bottom = round(height * .19), round(height * .94)
    with image.crop((0, top, width, bottom)) as facade:
        try:
            mark = blind_transcribe(facade, os.environ["OPENAI_API_KEY"].strip(), deadline=monotonic() + 12, include_conflicts=True)
        except VisionError:
            if not tight:
                return {"status": "vision_failed", **evidence}
            mark = None
        if not mark and tight:
            box = locate_fixed_plaque(facade)
            if box:
                first, second = reread_plate_characters(facade, box, located=True)
                mark = {"box": box, "surface": "plaque", "text": first or second, "secondRead": second,
                        "agrees": bool(first and first == second)}
        literals = list(dict.fromkeys(literal for literal in (mark["text"], mark.get("secondRead")) if literal)) if mark else []
        if mark and mark["text"] and not mark["agrees"] and len(literals) == 1 and mark["surface"] in PLATE_SURFACES:
            second, box = check_small_plate(facade, mark["box"])
            if second:
                if second == mark["text"]:
                    mark.update(box=box, agrees=True)
                else:
                    literals.append(second)
            elif tight:
                rereads = reread_plate_characters(facade, mark["box"])
                literals.extend(literal for literal in dict.fromkeys(rereads) if literal and literal not in literals)
                if all(rereads) and len(literals) == 1:
                    mark["agrees"] = True
    if not mark:
        return {"status": "unreadable", **evidence}
    if mark.get("crop") is not None:
        mark["crop"].close()
    physical = mark["surface"] in PLATE_SURFACES
    conflict = len(literals) > 1
    if not mark["agrees"] or not physical or conflict:
        x0, y0, x1, y1 = mark["box"]
        pending = {"status": "unreadable", "unconfirmed": mark["text"], "focus": [
            (x0 + x1) / (2 * width), (y0 + y1 + 2 * top) / (2 * height),
        ], **evidence}
        if physical and tight:
            pending["focusDetail"] = plate_detail(image, None, None, (x0, y0 + top, x1, y1 + top), bottom)["detail"]
        if physical:
            numbers = []
            for literal in literals:
                try:
                    number, _ = parse_street_plate(literal, street)
                    if number not in numbers:
                        numbers.append(number)
                except ValueError:
                    continue
            if numbers:
                pending["unconfirmedNumbers"] = numbers
            if conflict:
                pending["conflict"] = True
            elif numbers:
                detail = plate_detail(image, numbers[0], mark["text"], (x0, y0 + top, x1, y1 + top), bottom)
                pending["physicalCandidate"] = {field: detail[field] for field in ("number", "literal", "detail", "box")}
        return pending
    literal = mark["text"]
    try:
        number, _ = parse_street_plate(literal, street)
    except ValueError:
        return {"status": "unreadable", **evidence}
    x0, y0, x1, y1 = mark["box"]
    return {**plate_detail(image, number, literal, (x0, y0 + top, x1, y1 + top), bottom), **evidence}


def check_small_plate(image, location):
    """Return the independent reading even when it disagrees with the initial answer."""
    x0, y0, x1, y1 = location
    pad = max(10, (x1 - x0) * .6, (y1 - y0) * .6)
    bounds = (max(0, int(x0 - pad)), max(0, int(y0 - pad)),
              min(image.width, round(x1 + pad)), min(image.height, round(y1 + pad)))
    with image.crop(bounds) as crop, ImageOps.grayscale(crop) as gray:
        contrast = cv2.createCLAHE(clipLimit=3, tileGridSize=(4, 4)).apply(np.asarray(gray))
        with Image.fromarray(contrast).convert("RGB") as enhanced:
            content = [
                {"type": "input_text", "text": "Transcribe the characters on the single fixed address marker near the center. "
                 "Small painted, engraved or raised digits on a decorative plaque count. Both images show the same crop. "
                 "Report its surface and a tight 0–1000 bounding box for the digits. Return null when the characters are unclear."},
                image_input(crop, 900, 512, model=MODEL, lossless=True),
                image_input(enhanced, 900, 512, model=MODEL, lossless=True),
            ]
            try:
                read = ask_vision(os.environ["OPENAI_API_KEY"].strip(), MODEL, "street_small_plate",
                                  CROP_SCHEMA, content, 180, timeout=8)
            except VisionError:
                return None, None
    if read.get("surface") not in PLATE_SURFACES:
        return None, None
    # The first pass has already located this mark; the independent crop read confirms its text.
    return valid_text(read.get("text")), localized_box(read, bounds) or location


def locate_fixed_plaque(image):
    """Find a visually plausible fixed plaque even before any character is legible."""
    content = [{"type": "input_text", "text": "Locate the single most plausible permanent house-number plaque on the building "
                "near the middle of this photograph. Look for a small contrasting fixture on an outside wall or gate pillar, "
                "including oval or ornate plates. The digits can be blurry. Do not transcribe them. Exclude windows, drains, "
                "meters and movable objects. Return the full plaque's tight left, top, right, bottom box in integers from "
                "0 to 1000. Return null if there is no plausible plaque or if multiple plaques could be the target."},
               image_input(image, 1100, 850, model=RESCUE_MODEL, lossless=True)]
    try:
        result = ask_vision(os.environ["OPENAI_API_KEY"].strip(), RESCUE_MODEL, "street_plaque_location",
                            PLAQUE_LOCATION, content, 180, timeout=10)
    except VisionError:
        return None
    box = result.get("box")
    if not valid_box(box) or not all(8 <= end - start <= 350 for start, end in zip(box[:2], box[2:])):
        return None
    return tuple(value * dimension / 1000 for value, dimension in zip(box, image.size * 2))


def reread_plate_characters(image, box, *, located=False):
    left, top, right, bottom = box
    margin = max(8, max(right - left, bottom - top) * .32)
    bounds = (max(0, int(left - margin)), max(0, int(top - margin)),
              min(image.width, round(right + margin)), min(image.height, round(bottom + margin)))

    def transcribe(attempt):
        crop, model = attempt
        content = [{"type": "input_text", "text": "Read the actual raised or painted address characters on this marker. "
                    "Distinguish the inner digit strokes from the outer decorative border. Read from left to right, "
                    "checking any open angles and closed loops. Return the exact visible text, or null if unclear."},
                   image_input(crop, 1000, 640, model=model, lossless=True)]
        try:
            answer = ask_vision(os.environ["OPENAI_API_KEY"].strip(), model, "street_plate_characters",
                                TRANSCRIPTION, content, 100, timeout=10)
        except VisionError:
            return None
        return valid_text(answer.get("text"))

    with image.crop(bounds) as color, ImageOps.grayscale(color) as gray:
        levels = cv2.createCLAHE(clipLimit=4, tileGridSize=(4, 4)).apply(np.asarray(gray))
        with Image.fromarray(levels).convert("RGB") as contrast, ThreadPoolExecutor(max_workers=2) as pool:
            second_model = RESCUE_MODEL if located else MODEL
            reads = [pool.submit(copy_context().run, transcribe, attempt) for attempt in ((color, MODEL), (contrast, second_model))]
            first, second = [reading.result() for reading in reads]
    return first, second


def plate_detail(image, number, literal, box, usable_height):
    width, height = image.size
    x0, y0, x1, y1 = box
    # Keep material around the digits in view so the user can judge their placement.
    pad_x, pad_y = max(10, (x1 - x0) * .9), max(10, (y1 - y0) * 1.5)
    bounds = (max(0, int(x0 - pad_x)), max(0, int(y0 - pad_y)),
              min(width, round(x1 + pad_x)), min(usable_height, round(y1 + pad_y)))
    with image.crop(bounds) as detail:
        return {"status": "read", "number": number, "literal": literal,
                "center": [(x0 + x1) / (2 * width), (y0 + y1) / (2 * height)],
                "box": [x0 / width, y0 / height, x1 / width, y1 / height],
                "detail": jpeg_data(detail, 400, 260)}
