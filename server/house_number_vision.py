"""Read visible address clues and verify the strongest readings against image crops."""

import base64
import binascii
import io
import json
import logging
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from concurrent.futures import ThreadPoolExecutor
from math import ceil, floor
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps

from local_house_ocr import find_local_number, normalize_number

LOG = logging.getLogger(__name__)
_dispatch_hook = ContextVar("vision_dispatch_hook", default=None)


@contextmanager
def count_vision_dispatches(hook):
    token = _dispatch_hook.set(hook)
    try:
        yield
    finally:
        _dispatch_hook.reset(token)


def before_model_dispatch():
    if hook := _dispatch_hook.get():
        hook()


async def on_model_http_request(_request):
    before_model_dispatch()


MODEL = "gpt-5.4-mini"
CROP_MODEL = "gpt-5.4"
RESCUE_MODEL = "gpt-6.2-sol"
PHOTO_READ_SECONDS = 60
SCENE_SIZE = 2048
SCAN_VIEWS = ("scene", "lower_left", "lower_right")
MAX_CANDIDATES = 10
MAX_CROPS = 4
SMALL_MARK_WIDTH = 60  # Width in thousandths of the original photo.
MARK_COLUMNS = "ABCDEFGH"
MARK_ROWS = "KLMNOP"
SURFACE_PRIORITY = {
    "plaque": 3, "pillar": 3, "door": 3, "gate": 3, "wall": 3,
    "mailbox": 2, "bin": 1, "other": 1, "vehicle_plate": 0,
}
ASSOCIATION_PRIORITY = {"target": 2, "uncertain": 1, "neighbor": 0}
NUMBER_ROLES = ("address_mark", "other_text")

SCENE_GUIDANCE = """
For singleFrontage, judge the whole image. Return true only when it depicts one home's entry
area and separate neighboring entrances are absent. Return false if you can see entrances
to more than one home, even if only one is readable, or cannot identify the entry area.
A door and window in the same continuous wall, or an outside gate and the door behind it,
are parts of the same entrance.
"""

SCAN_PROMPT = SCENE_GUIDANCE + """
Inspect the photo for visible house-number clues. Malaysian landed
houses often display numbers on gate pillars, metal gates, mailboxes, or marked bins. Report each readable
number on a plaque, pillar, door, gate, wall, mailbox, rubbish bin, or other object. A number
painted on a bin is a clue. Include the tight box of each visible vehicle plate near a possible
house-number mark, with surface: vehicle_plate, number: null, role: other_text, and
association: uncertain. Never transcribe any plate characters, including all-digit plates.
Preserve a visible letter suffix. Copy only visible characters and never infer from a sequence.
Keep distinct nearby numbers and their surfaces as separate entries. Use address_mark for a
number apparently identifying a property, including a plain number on its gate or bin. Use
other_text for years, postcodes, utility serial numbers, municipal bin IDs, rental signs, phone numbers, and
similar inscriptions. If a plaque has a full street address, transcribe only its house number.
Ignore fragments of text on damaged advertisements. Use target when the photographed home
clearly owns the object. Its window, side wall and gate posts can all be part of the same
frontage. Use neighbor only for a visibly separate home, and uncertain for shared spaces,
unclear frontage, or two equally prominent homes. Mark a visible address plate with unreadable digits
using number: null, so its crop can be checked. Use a tight box around the characters or
unreadable plate as [left, top, right, bottom], scaled to 0–1000 across each image axis.
Return at most ten entries, prioritizing possible address marks at the photographed home
and any nearby vehicle plates that could be confused with them.
"""

DETAIL_SCAN_PROMPT = SCAN_PROMPT + """
The scene view is the full photo. The two detail views zoom into the lower portions of the
same photo. Scrutinize outer gate pillars, low markings on mailboxes and bins, and the edges
of the entrance, as well as the full scene. Use only the scene to judge which home owns
each object. Report each marking once in the view where it is clearest. Use that view's
name and its own 0–1000 coordinates, without converting them to the full image.
"""

CROP_PROMPT = "The first image shows the entire scene. " + SCENE_GUIDANCE + """
Use the whole scene to independently judge which entrance was
photographed and whether each named object belongs to it. Then inspect each indexed crop.
Use association: target only for the clear primary entrance or its objects, neighbor for a
different one, and uncertain if multiple entrances are equally featured or ownership is
unclear. A number beside a window, side wall or gate of the same uninterrupted frontage
belongs to that house even when it sits away from the door. Treat something as a neighboring
property only if you can identify its separate frontage. Legibility alone does not establish
ownership of a number.

The crop location and the suggested surface are approximate. Look in the region for the
marked object and correct its surface from the pixels, for example if a small box is a
mailbox. A letter box attached to a gate or wall is a mailbox. A freestanding waste
container is a bin. Use surface: null if the marked object cannot be identified. Do not pick a number
on a separate entrance or a different object elsewhere in the crop. Use isAddressMark: true for a
property-number marking on the object. Read its digits and any small suffix letter,
including superscripts. Use number: null if you cannot read it. Use only the crop to transcribe.
Use isAddressMark: false with number: null if the crop clearly shows unrelated text (such as
a rental sign, municipal bin ID, utility tag, or vehicle plate), or if the surface is clearly visible with
no plausible number marking. Label vehicle plates as surface: vehicle_plate and do not transcribe
them. If the surface is unclear or there are competing readings,
use isAddressMark: null and number: null.
"""

MARKED_PROMPT = """
Transcribe the physical property number in the image. The colored outline in the first image
locates the mark, and the remaining images show its interior at higher magnification. Inspect
the engraved or raised characters one at a time. Describe how the strokes and enclosed holes
distinguish the shapes. Ignore wear, shadow, and the colored outline. Include a letter suffix only
when its shape is visible. Return null when the complete number cannot be read from the pixels.
Use the original scene to identify the surface and decide whether the marked object belongs to
the photographed entrance. A house number on an attached gate post or an assigned bin can be
an address mark. Vehicle plates, utility tags, and unrelated text are never address marks. Use
isAddressMark: null when the object or role is unclear.
""" + SCENE_GUIDANCE

INSCRIPTION_PROMPT = """
These are enlarged views of the exact same inscription. Transcribe the physical address marking.
Analyze each glyph independently, comparing grayscale and color views. Trace faint joins
between lobes and distinguish enclosed counters from an open edge. Describe the visible strokes,
including whether each hole is enclosed and how surface staining affects it. Include a letter
suffix only if visible. Return null if the strokes cannot distinguish the characters. Do not
infer any character from an address or a numbering sequence.
"""

LOCATE_INSCRIPTION_PROMPT = """
Locate the small physical address marking associated with the shown entrance. Look for the
actual inscription, excluding vehicle plates, advertisements, and the entire gate or post.
Use the image only to locate the complete group of written characters. Do not transcribe them.
The grid is a location aid. Columns use the letters at the top and rows the letters at left.
Return the smallest list of cells covering the full inscription, in column then row notation
such as BK. Return an empty list if there is no identifiable address marking.
"""


def object_schema(properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


SCAN_CLUE_FIELDS = {
    "number": {"type": ["string", "null"]},
    "surface": {"type": "string", "enum": list(SURFACE_PRIORITY)},
    "association": {"type": "string", "enum": list(ASSOCIATION_PRIORITY)},
    "role": {"type": "string", "enum": list(NUMBER_ROLES)},
    "box": {"type": "array", "minItems": 4, "maxItems": 4, "items": {"type": "integer"}},
}
SCAN_SCHEMA = object_schema({
    "singleFrontage": {"type": "boolean"},
    "candidates": {"type": "array", "maxItems": MAX_CANDIDATES, "items": object_schema(SCAN_CLUE_FIELDS)},
})
DETAIL_SCAN_SCHEMA = object_schema({
    "singleFrontage": {"type": "boolean"},
    "candidates": {
        "type": "array", "maxItems": MAX_CANDIDATES,
        "items": object_schema({
            **SCAN_CLUE_FIELDS,
            "view": {"type": "string", "enum": list(SCAN_VIEWS)},
        }),
    },
})
CROP_SCHEMA = object_schema({
    "singleFrontage": {"type": "boolean"},
    "readings": {
        "type": "array", "maxItems": MAX_CROPS,
        "items": object_schema({
            "index": {"type": "integer"}, "number": {"type": ["string", "null"]},
            "isAddressMark": {"type": ["boolean", "null"]},
            "association": {"type": "string", "enum": list(ASSOCIATION_PRIORITY)},
            "surface": {"type": ["string", "null"], "enum": [*SURFACE_PRIORITY, None]},
        }),
    },
})
INSCRIPTION_FIELDS = {
    "number": {"type": ["string", "null"]}, "strokes": {"type": "string"},
    "legibility": {"type": "string", "enum": ["clear", "uncertain", "unreadable"]},
}
INSCRIPTION_SCHEMA = object_schema(INSCRIPTION_FIELDS)
MARKED_SCHEMA = object_schema({
    **INSCRIPTION_FIELDS,
    "singleFrontage": {"type": "boolean"},
    "isAddressMark": {"type": ["boolean", "null"]},
    "association": {"type": "string", "enum": list(ASSOCIATION_PRIORITY)},
    "surface": {"type": ["string", "null"], "enum": [*SURFACE_PRIORITY, None]},
})
MARK_CELLS_SCHEMA = object_schema({
    "cells": {"type": "array", "maxItems": 4,
              "items": {"type": "string", "enum": [x + y for y in MARK_ROWS for x in MARK_COLUMNS]}},
})


class VisionError(Exception):
    pass


class VisionKeyRequired(VisionError):
    pass


def open_photo(encoded, *, max_pixels=25_000_000):
    Image.MAX_IMAGE_PIXELS = 25_000_000
    try:
        image_bytes = base64.b64decode(encoded, validate=True)
        with Image.open(io.BytesIO(image_bytes)) as source:
            if source.format not in ("JPEG", "PNG") or source.width * source.height > max_pixels:
                raise ValueError
            return ImageOps.exif_transpose(source).convert("RGB")
    except (ValueError, TypeError, OSError, binascii.Error, Image.DecompressionBombError):
        raise ValueError("Upload a valid JPG or PNG photo.") from None


def resized_photo(photo, limit, minimum=0):
    peak = max(photo.size)
    if peak > limit:
        return ImageOps.contain(photo, (limit, limit), Image.Resampling.LANCZOS)
    if peak < minimum:
        size = tuple(max(1, round(length * minimum / peak)) for length in photo.size)
        return photo.resize(size, Image.Resampling.LANCZOS)
    return photo


def jpeg_data(photo, limit, minimum=0):
    output = io.BytesIO()
    resized_photo(photo, limit, minimum).save(output, format="JPEG", quality=91)
    return "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode("ascii")


def image_input(photo, limit, minimum=0, *, model=MODEL, lossless=False):
    detail = "original" if model == RESCUE_MODEL else "high"
    if lossless:
        output = io.BytesIO()
        resized_photo(photo, limit, minimum).save(output, format="PNG")
        url = "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii")
    else:
        url = jpeg_data(photo, limit, minimum)
    return {"type": "input_image", "detail": detail, "image_url": url}


def distinct_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate response field")
    return fields


def ask_vision(key, model, name, schema, content, token_limit, *, timeout=28, deadline=None, reasoning="low"):
    if deadline is not None:
        timeout = min(timeout, deadline - monotonic())
        if timeout <= 0:
            raise VisionError("The photo reading did not finish. Try again.")
    payload = {
        "model": model,
        "store": False,
        "max_output_tokens": token_limit,
        "input": [{"role": "user", "content": content}],
        "text": {"format": {"type": "json_schema", "name": name, "strict": True, "schema": schema}},
    }
    if model == RESCUE_MODEL:
        payload["reasoning"] = {"effort": reasoning}
        payload["max_output_tokens"] = max(token_limit, 1400)
    request = Request(
        "https://api.openai.com/v1/responses", data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    before_model_dispatch()
    try:
        with urlopen(request, timeout=timeout) as response:
            result = json.load(response)
    except HTTPError as error:
        LOG.warning("OpenAI returned HTTP %s for %s", error.code, name)
        raise VisionError("OpenAI could not read the number. Check the API Key and usage, or enter the number manually.") from None
    except (OSError, URLError, ValueError):
        raise VisionError("The photo reading did not finish. Try again.") from None
    try:
        if result.get("status") != "completed":
            raise VisionError("The photo reading did not finish. You can enter the number manually.")
        parts = [part for item in result.get("output", []) if item.get("type") == "message"
                 for part in item.get("content", [])]
        if any(part.get("type") == "refusal" for part in parts):
            raise ValueError
        output = "".join(part["text"] for part in parts if part.get("type") == "output_text")
        return json.loads(output, object_pairs_hook=distinct_fields)
    except (AttributeError, KeyError, TypeError, ValueError):
        LOG.warning("OpenAI returned an invalid response for %s", name)
        raise VisionError("The photo reader returned invalid data. Try again.") from None


def normalize_box(box, scene_size):
    if not isinstance(box, list) or len(box) != 4 or not all(type(value) is int and value >= 0 for value in box):
        raise ValueError("invalid box")
    if max(box) > 1000:
        # Some vision responses use the submitted image's pixel coordinates.
        pixel_axes = (*scene_size, *scene_size)
        if any(value > size for value, size in zip(box, pixel_axes, strict=True)):
            raise ValueError("box extends beyond the submitted image")
        box = [round(value * 1000 / size) for value, size in zip(box, pixel_axes, strict=True)]
    left, top, right, bottom = box
    if left >= right or top >= bottom:
        raise ValueError("empty box")
    return box


def detail_views(photo, scene):
    width, height = photo.size
    top = int(height * .40)
    bounds = {
        "lower_left": (0, top, max(1, int(width * .62)), height),
        "lower_right": (int(width * .38), top, width, height),
    }
    views = dict(scene)
    for name, region in bounds.items():
        views[name] = (region, resized_photo(photo.crop(region), 1152, 768))
    return views


def box_in_photo(box, view, photo_size):
    (left, top, right, bottom), image = view
    return [
        round((offset + value * span / 1000) * 1000 / full)
        for value, offset, span, full in zip(
            normalize_box(box, image.size), (left, top, left, top),
            (right - left, bottom - top, right - left, bottom - top),
            (*photo_size, *photo_size), strict=True,
        )
    ]


def scan_candidates(result, views, photo_size):
    if (not isinstance(result, dict) or set(result) != {"candidates", "singleFrontage"}
            or type(result["singleFrontage"]) is not bool):
        raise VisionError("The photo reader returned invalid data. Try again.")
    if not isinstance(result["candidates"], list) or len(result["candidates"]) > MAX_CANDIDATES:
        raise VisionError("The photo reader returned invalid data. Try again.")
    clues = []
    excluded_boxes = []
    seen = set()
    fields = set(SCAN_CLUE_FIELDS)
    if len(views) > 1:
        fields.add("view")
    for item in result["candidates"]:
        try:
            if set(item) != fields:
                continue
            surface, association, box = item["surface"], item["association"], item["box"]
            if (surface not in SURFACE_PRIORITY
                    or association not in ASSOCIATION_PRIORITY or item["role"] not in NUMBER_ROLES):
                continue
            box = box_in_photo(box, views[item.get("view", "scene")], photo_size)
            if surface == "vehicle_plate":
                excluded_boxes.append(box)
                continue
            number = normalize_number(item["number"])
            identity = (number, surface, association, item["role"], *box)
            if identity not in seen:
                clues.append({
                    "number": number, "surface": surface, "association": association,
                    "role": item["role"], "box": box,
                })
                seen.add(identity)
        except (KeyError, TypeError, ValueError):
            continue
    clues.sort(key=lambda clue: (
        clue["role"] == "address_mark", ASSOCIATION_PRIORITY[clue["association"]],
        SURFACE_PRIORITY[clue["surface"]], clue["number"] is not None,
    ), reverse=True)
    return clues, result["singleFrontage"], excluded_boxes


def evidence_region(photo, box):
    left, top, right, bottom = (
        value * size / 1000 for value, size in zip(box, (*photo.size, *photo.size), strict=True)
    )
    # Keep the entrance around the estimated box so an offset cannot cut off a small plate.
    pad_x = max((right - left) * .65, photo.width * .21)
    pad_y = max((bottom - top) * .65, photo.height * .17)
    return (
        max(0, int(left - pad_x)), max(0, int(top - pad_y)),
        min(photo.width, round(right + pad_x)), min(photo.height, round(bottom + pad_y)),
    )


def pixel_box(box, size):
    left, top, right, bottom = box
    width, height = size
    return (floor(left * width / 1000), floor(top * height / 1000),
            ceil(right * width / 1000), ceil(bottom * height / 1000))


def mask_vehicle_plates(photo, boxes):
    masked = photo.copy()
    for box in boxes:
        masked.paste((36, 36, 36), pixel_box(box, photo.size))
    return masked


def locate_inscription(photo, box, key, deadline):
    left, top, right, bottom = evidence_region(photo, box)
    crop = resized_photo(photo.crop((left, top, right, bottom)), 900, 900)
    width, height = crop.size
    gutter = 36
    grid = Image.new("RGB", (width + gutter, height + gutter), "#17252e")
    grid.paste(crop, (gutter, gutter))
    draw = ImageDraw.Draw(grid, "RGBA")
    line = (41, 220, 243, 118)
    for index, letter in enumerate(MARK_COLUMNS):
        x = gutter + round(index * width / len(MARK_COLUMNS))
        label_x = gutter + round((index + .5) * width / len(MARK_COLUMNS))
        draw.line((x, gutter, x, height + gutter), fill=line, width=2)
        draw.text((label_x, gutter / 2), letter, anchor="mm", fill="white", font_size=22)
    for index, letter in enumerate(MARK_ROWS):
        y = gutter + round(index * height / len(MARK_ROWS))
        label_y = gutter + round((index + .5) * height / len(MARK_ROWS))
        draw.line((gutter, y, width + gutter, y), fill=line, width=2)
        draw.text((gutter / 2, label_y), letter, anchor="mm", fill="white", font_size=22)

    result = ask_vision(key, RESCUE_MODEL, "house_mark_cells", MARK_CELLS_SCHEMA,
                        [{"type": "input_text", "text": LOCATE_INSCRIPTION_PROMPT},
                         image_input(grid, 1000, model=RESCUE_MODEL, lossless=True)],
                        2100, deadline=deadline, reasoning="medium")
    cells = result.get("cells") if isinstance(result, dict) else None
    if not isinstance(cells, list) or not 1 <= len(cells) <= 4:
        return None
    if any(not isinstance(cell, str) or len(cell) != 2
           or cell[0] not in MARK_COLUMNS or cell[1] not in MARK_ROWS for cell in cells):
        return None
    columns = [MARK_COLUMNS.index(cell[0]) for cell in cells]
    rows = [MARK_ROWS.index(cell[1]) for cell in cells]
    if max(columns) - min(columns) > 2 or max(rows) - min(rows) > 2:
        return None

    def extent(first, last, count, origin, end):
        # Include adjacent strokes at a cell boundary without sending the grid to the reader.
        low, high = first / count, (last + 1) / count
        pad = max(.025, (high - low) * .17)
        return (origin + round(max(0, low - pad) * (end - origin)),
                origin + round(min(1, high + pad) * (end - origin)))

    x0, x1 = extent(min(columns), max(columns), len(MARK_COLUMNS), left, right)
    y0, y1 = extent(min(rows), max(rows), len(MARK_ROWS), top, bottom)
    old_x0, old_y0, old_x1, old_y1 = (value * side / 1000 for value, side in
                                    zip(box, (*photo.size, *photo.size), strict=True))
    # The scene scan only estimates the location. Allow a close correction while
    # rejecting jumps to an unrelated marking elsewhere in the entrance crop.
    gap_x = max(x0 - old_x1, old_x0 - x1)
    gap_y = max(y0 - old_y1, old_y0 - y1)
    if gap_x > (right - left) / (2 * len(MARK_COLUMNS)) or gap_y > (bottom - top) / (2 * len(MARK_ROWS)):
        return None
    return x0, y0, x1, y1


def outlined_interiors(mask, min_span):
    # Close tiny compression gaps, then check the original mask for four supported sides.
    closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), dtype=np.uint8))
    contours, hierarchy = cv2.findContours(closed, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    if hierarchy is None:
        return
    for contour, (_, _, _, parent) in zip(contours, hierarchy[0], strict=True):
        if parent < 0:
            continue
        x, y, width, height = cv2.boundingRect(contours[parent])
        if min(width, height) < min_span or width * height > mask.size / 5:
            continue
        hole_x, hole_y, hole_width, hole_height = cv2.boundingRect(contour)
        # A hole contour includes the neighboring border pixels.
        left, top = hole_x + 1, hole_y + 1
        right, bottom = hole_x + hole_width - 1, hole_y + hole_height - 1
        if not (0 < left - x <= width / 5 and 0 < x + width - right <= width / 5
                and 0 < top - y <= height / 5 and 0 < y + height - bottom <= height / 5):
            continue
        bands = (mask[y:top, x:x + width], mask[bottom:y + height, x:x + width],
                 mask[top:bottom, x:left], mask[top:bottom, right:x + width])
        inner = mask[top:bottom, left:right]
        # Compression can widen the contour's bounding band while preserving a continuous stroke.
        if (all(np.count_nonzero(band, axis=axis).max() >= .9 * band.shape[axis]
                for band, axis in zip(bands, (1, 1, 0, 0), strict=True))
                and cv2.countNonZero(inner) <= .12 * inner.size):
            yield left, top, right, bottom


def outlined_region(photo):
    # open_photo bounds the input pixels. Keep native masks so thin outlines survive.
    min_span = 14 * max(1, max(photo.size) / 1600)
    hue, saturation, value = cv2.split(cv2.cvtColor(np.asarray(photo), cv2.COLOR_RGB2HSV))
    cv2.multiply(saturation, value, dst=saturation, scale=1 / 255)
    saturated = cv2.compare(saturation, 80, cv2.CMP_GE)
    del saturation, value
    counts = cv2.calcHist([hue], [0], saturated, [180], [0, 180]).ravel()
    hues = np.arange(180)
    lookup = np.zeros(256, dtype=np.uint8)
    regions = []
    for _ in range(8):
        # OpenCV hue wraps at 180. Nearby shades of the same ink can differ after JPEG compression.
        distance = abs(hues - counts.argmax())
        nearby = np.minimum(distance, 180 - distance) <= 8
        if counts[nearby].sum() < 60:
            break
        counts[nearby] = 0
        lookup[:180] = nearby * 255
        mask = cv2.bitwise_and(cv2.LUT(hue, lookup), saturated)
        for region in outlined_interiors(mask, min_span):
            if any(all(abs(a - b) <= 2 for a, b in zip(region, previous, strict=True)) for previous in regions):
                continue
            regions.append(region)
            if len(regions) > 1:
                return None
    return regions[0] if regions else None


def read_inscription(result):
    try:
        if result["legibility"] not in ("clear", "uncertain"):
            return None
        return normalize_number(result["number"])
    except (KeyError, TypeError, ValueError):
        return None


def inscription_views(photo, region):
    mark = resized_photo(photo.crop(region), 650, 650)
    gray = ImageOps.autocontrast(ImageOps.grayscale(mark), cutoff=2)
    enhanced = ImageEnhance.Contrast(gray).enhance(1.4).filter(
        ImageFilter.UnsharpMask(radius=4, percent=155, threshold=3),
    )
    images = [image_input(view, 650, model=RESCUE_MODEL, lossless=True) for view in (mark, gray, enhanced)]
    return mark, images


def recognize_outlined_number(photo, region, key, deadline):
    mark, images = inscription_views(photo, region)
    scene = image_input(photo, SCENE_SIZE, model=RESCUE_MODEL, lossless=True)
    context = ask_vision(key, RESCUE_MODEL, "outlined_address_mark", MARKED_SCHEMA,
                         [{"type": "input_text", "text": MARKED_PROMPT}, scene, *images[:2]],
                         3600, deadline=deadline, reasoning="medium")
    if not isinstance(context, dict) or context.get("isAddressMark") is False:
        return None
    surface = context.get("surface")
    association = context.get("association")
    if not isinstance(surface, str) or surface not in SURFACE_PRIORITY or surface == "vehicle_plate":
        return None
    if not isinstance(association, str) or association not in ASSOCIATION_PRIORITY:
        return None
    if context.get("singleFrontage") is not True and association == "target":
        association = "uncertain"

    number = read_inscription(context) if context.get("isAddressMark") is True else None
    reread = None
    clear = context.get("legibility") == "clear"
    if number and association == "target":
        try:
            independent = ask_vision(key, RESCUE_MODEL, "address_inscription", INSCRIPTION_SCHEMA,
                                     [{"type": "input_text", "text": INSCRIPTION_PROMPT}, *images],
                                     3600, deadline=deadline, reasoning="medium")
            reread = read_inscription(independent)
            clear = clear or (reread is not None and independent.get("legibility") == "clear")
        except VisionError:
            LOG.warning("Outlined house-number read could not be independently checked")

    verified = number is not None and number == reread and clear
    clue = {
        "number": number, "alternate": reread if reread != number else None,
        "surface": surface, "association": association, "role": "address_mark",
        "box": [round(value * 1000 / size) for value, size in zip(region, (*photo.size, *photo.size), strict=True)],
        "readFromCrop": verified, "cropRejected": False, "image": jpeg_data(mark, 480),
    }
    return {"number": number if verified else None, "candidates": [clue]}


def is_target_address(clue):
    return clue["association"] == "target" and clue["role"] == "address_mark"


def is_outside_target(clue):
    return clue["association"] == "neighbor" or clue["role"] == "other_text"


def is_non_target_number(number, clues):
    return number is not None and any(
        is_outside_target(clue) and number in (clue["number"], clue.get("alternate")) for clue in clues
    )


def has_crop_read(clue):
    return not clue["cropRejected"] and (clue["readFromCrop"] or clue["alternate"] is not None)


def limit_number_evidence(result):
    clues = result["candidates"]
    if len(clues) <= MAX_CANDIDATES:
        return {"number": result["number"], "candidates": clues}
    target_numbers = {number for clue in clues if is_target_address(clue)
                      for number in (clue["number"], clue["alternate"]) if number}

    def priority(index):
        clue = clues[index]
        if is_target_address(clue) and has_crop_read(clue):
            return 0
        if is_outside_target(clue) and target_numbers.intersection((clue["number"], clue["alternate"])):
            return 1
        return 2

    # Evaluate the full set first, then prefer evidence that explains a conflict.
    kept = sorted(range(len(clues)), key=priority)[:MAX_CANDIDATES]
    return {"number": result["number"], "candidates": [clues[index] for index in sorted(kept)]}


def reread_crops(scene, clues, crops, key, model, *, timeout=28, deadline=None):
    indices = [index for index, clue in enumerate(clues)
               if is_target_address(clue)][:MAX_CROPS]
    if not indices:
        return {}, False
    content = [{"type": "input_text", "text": CROP_PROMPT}, image_input(scene, 1280, model=model)]
    for index in indices:
        surface = clues[index]["surface"]
        if surface in {"mailbox", "bin"}:
            surface = "box or container"
        content.extend([
            {"type": "input_text", "text": f"Image index {index}; possible surface: {surface}."},
            image_input(crops[index], 1024, 448, model=model),
        ])
    result = ask_vision(
        key, model, "house_number_crops", CROP_SCHEMA, content, 500, timeout=timeout, deadline=deadline,
    )
    if (not isinstance(result, dict) or set(result) != {"readings", "singleFrontage"}
            or type(result["singleFrontage"]) is not bool or not isinstance(result["readings"], list)):
        raise VisionError("The close-up reading did not finish.")
    readings = {}
    try:
        for item in result["readings"]:
            index = item["index"]
            mark = item["isAddressMark"]
            association = item["association"]
            surface = item["surface"]
            if (type(index) is not int or index not in indices or index in readings
                    or (mark is not None and type(mark) is not bool) or association not in ASSOCIATION_PRIORITY):
                raise ValueError
            if surface is not None and surface not in SURFACE_PRIORITY:
                raise ValueError
            number = normalize_number(item["number"]) if mark is True and surface != "vehicle_plate" else None
            readings[index] = (number, mark is False, association, surface)
    except (KeyError, TypeError, ValueError):
        raise VisionError("The close-up reader returned invalid data.") from None
    return readings, result["singleFrontage"]


def suggested_number(clues):
    target = [clue for clue in clues if is_target_address(clue) and not clue["cropRejected"]
              and (clue["number"] or clue["alternate"])]
    if not target:
        return None
    best = max(SURFACE_PRIORITY[clue["surface"]] for clue in target)
    contenders = [clue for clue in target if SURFACE_PRIORITY[clue["surface"]] == best]
    values = {value for clue in contenders for value in (clue["number"], clue["alternate"]) if value}
    if len(values) != 1 or not any(clue["readFromCrop"] for clue in contenders):
        return None
    number = values.pop()
    if number.isdigit():
        extensions = {clue["number"] for clue in target if clue["readFromCrop"]
                      and clue["number"][-1].isalpha() and clue["number"][:-1] == number}
        if extensions:
            number = extensions.pop() if len(extensions) == 1 else None
    return None if is_non_target_number(number, clues) else number


def box_overlap(first, second):
    left, top, right, bottom = first
    x1, y1, x2, y2 = second
    return max(0, min(right, x2) - max(left, x1)) * max(0, min(bottom, y2) - max(top, y1))


def same_mark(first, second, *, allow_containment=False):
    overlap = box_overlap(first, second)
    if not overlap:
        return first == second
    left, top, right, bottom = first
    x1, y1, x2, y2 = second
    if allow_containment and x1 <= left + 2 and y1 <= top + 2 and x2 >= right - 2 and y2 >= bottom - 2:
        return True
    union = (right - left) * (bottom - top) + (x2 - x1) * (y2 - y1) - overlap
    return overlap >= .8 * union or all(abs(a - b) <= 2 for a, b in zip(first, second, strict=True))


def exclude_vehicle_plates(clues, excluded_boxes):
    return [clue for clue in clues
            if not any(same_mark(clue["box"], box, allow_containment=True) for box in excluded_boxes)]


def preserve_retry_evidence(result, earlier):
    candidates = [clue for clue in result["candidates"]
                  if not is_target_address(clue) or clue["alternate"] is not None
                  or not is_non_target_number(clue["number"], earlier)]

    keep_primary_clues = not any(has_crop_read(clue) for clue in candidates)
    ruled_out = [clue["box"] for clue in candidates if clue["cropRejected"] or is_outside_target(clue)]

    def reading(clue):
        return (clue["number"], clue["alternate"], clue["association"], clue["role"])

    def strength(clue):
        return (has_crop_read(clue), clue["cropRejected"], SURFACE_PRIORITY[clue["surface"]])

    for clue in earlier:
        if not is_outside_target(clue):
            target_read = is_target_address(clue) and has_crop_read(clue)
            if not (target_read or keep_primary_clues) or any(same_mark(clue["box"], box) for box in ruled_out):
                continue
        duplicate = next((index for index, other in enumerate(candidates)
                          if reading(other) == reading(clue) and same_mark(other["box"], clue["box"])), None)
        if duplicate is None:
            candidates.append(clue)
        elif strength(clue) > strength(candidates[duplicate]):
            candidates[duplicate] = clue

    number = result["number"]
    if number is not None and suggested_number(candidates) != number:
        number = None
    return {"number": number, "candidates": candidates}


def read_inscription_views(images, key, deadline):
    with ThreadPoolExecutor(max_workers=2) as executor:
        checks = [executor.submit(
            copy_context().run, ask_vision, key, RESCUE_MODEL, f"localized_inscription_{index}", INSCRIPTION_SCHEMA,
            [{"type": "input_text", "text": INSCRIPTION_PROMPT}, *views],
            3600, deadline=deadline, reasoning="medium",
        ) for index, views in enumerate((images[:2], images[1:]), start=1)]
        readings = []
        for check in checks:
            try:
                readings.append(check.result())
            except VisionError:
                LOG.warning("One of the independent inscription reads was unavailable")
                readings.append({})
    return readings


def recheck_small_inscription(photo, result, key, deadline):
    clues = result["candidates"]
    target = [clue for clue in clues if is_target_address(clue) and not clue["cropRejected"]]
    if not target:
        return None
    rank = max(SURFACE_PRIORITY[clue["surface"]] for clue in target)
    best = [clue for clue in target if SURFACE_PRIORITY[clue["surface"]] == rank]
    if len(best) != 1:
        return None
    clue, = best
    box = clue["box"]
    if box[2] - box[0] > SMALL_MARK_WIDTH and clue["readFromCrop"] and not clue["alternate"]:
        return None

    verified = False
    clue["readFromCrop"] = False
    if deadline - monotonic() < 12:
        return {**result, "number": None}
    try:
        region = locate_inscription(photo, box, key, deadline)
        if region:
            refined_box = [round(value * 1000 / side) for value, side in
                           zip(region, (*photo.size, *photo.size), strict=True)]
            # The optical readers cannot establish the surface in a crop with both marks.
            if any(box_overlap(refined_box, plate) for plate in result["excluded_boxes"]):
                return {**result, "number": None}
            mark, images = inscription_views(photo, region)
            clue["box"] = refined_box
            clue["image"] = jpeg_data(mark, 480)
            readings = read_inscription_views(images, key, deadline)
            first, second = map(read_inscription, readings)
            if first and second:
                clue["number"] = first
                clue["alternate"] = second if second != first else None
                verified = first == second and any(reading.get("legibility") == "clear" for reading in readings)
            elif clue["number"] is None:
                clue["number"] = first or second
    except VisionError:
        LOG.warning("Small house-number inscription could not be independently checked")

    clue["readFromCrop"] = verified
    return {**result, "number": suggested_number(clues) if verified else None}


def recognize_numbers(photo, key, *, scan_model=MODEL, crop_model=CROP_MODEL, deadline=None, known_plate_boxes=()):
    scene = resized_photo(photo, SCENE_SIZE)
    views = {"scene": ((0, 0, *photo.size), scene)}
    content = [{"type": "input_text", "text": SCAN_PROMPT}, image_input(scene, SCENE_SIZE, model=scan_model)]
    result = ask_vision(key, scan_model, "house_number_clues", SCAN_SCHEMA, content, 1800, deadline=deadline)
    clues, scan_single, plates = scan_candidates(result, views, photo.size)
    excluded_boxes = [*known_plate_boxes, *plates]
    clues = exclude_vehicle_plates(clues, excluded_boxes)
    crop_timeout = 28
    has_address_mark = any(
        clue["role"] == "address_mark" and (
            clue["number"] is not None or (
                clue["association"] == "target" and clue["surface"] in {"plaque", "pillar", "mailbox", "bin"}
            )
        )
        for clue in clues
    )
    if scan_single and not has_address_mark:
        # Use the extra views only when the full scene has no readable or localized target mark.
        crop_timeout = 14
        zoomed_views = detail_views(photo, views)
        content = [{"type": "input_text", "text": DETAIL_SCAN_PROMPT}]
        for name, (_, view) in zoomed_views.items():
            content.extend([{"type": "input_text", "text": f"View: {name}."}, image_input(view, SCENE_SIZE, model=scan_model)])
        try:
            details = ask_vision(
                key, scan_model, "house_number_details", DETAIL_SCAN_SCHEMA, content, 1800,
                timeout=14, deadline=deadline,
            )
            detail_clues, detail_single, detail_excluded = scan_candidates(details, zoomed_views, photo.size)
            excluded_boxes.extend(detail_excluded)
            clues = exclude_vehicle_plates(clues, excluded_boxes)
            detail_clues = exclude_vehicle_plates(detail_clues, excluded_boxes)
            if any(is_target_address(clue) and clue["number"] for clue in detail_clues):
                scene_context = [clue for clue in clues if clue["number"] and is_outside_target(clue)
                                 and not is_non_target_number(clue["number"], detail_clues)]
                clues = [*detail_clues, *scene_context]
                scan_single = detail_single
        except VisionError:
            LOG.warning("Entrance detail scan failed; continuing with the full-scene scan")
    regions = [evidence_region(photo, clue["box"]) for clue in clues]
    cropped_photo = mask_vehicle_plates(photo, excluded_boxes) if regions and excluded_boxes else photo
    crop_scene = resized_photo(cropped_photo, SCENE_SIZE) if cropped_photo is not photo else scene
    crops = [cropped_photo.crop(region) for region in regions]
    try:
        readings, crop_single = reread_crops(crop_scene, clues, crops, key, crop_model, timeout=crop_timeout, deadline=deadline)
    except VisionError:
        LOG.warning("House-number crop read failed; preserving the original clues for review")
        readings, crop_single = {}, False
    new_plates = [clues[index]["box"] for index, (_, _, _, surface) in readings.items() if surface == "vehicle_plate"]
    if new_plates:
        excluded_boxes.extend(new_plates)
        plate_regions = [pixel_box(box, photo.size) for box in new_plates]
        # A reading from before this plate was identified may have picked up its digits.
        readings = {index: reading for index, reading in readings.items()
                    if not any(box_overlap(regions[index], plate) for plate in plate_regions)}
        cropped_photo = mask_vehicle_plates(cropped_photo, new_plates)
        crops = [cropped_photo.crop(region) for region in regions]
    single_frontage = scan_single and crop_single
    evidence = []
    for index, clue in enumerate(clues):
        initial = clue["number"]
        reread, rejected, association, surface = readings.get(index, (None, False, clue["association"], None))
        # A clearly read suffix can complete a digits-only scan of the same number.
        extends_number = initial and reread and reread[-1].isalpha() and reread[:-1] == initial
        alternate = reread if initial and reread != initial and not extends_number else None
        evidence.append({
            **clue, "surface": surface or clue["surface"], "number": reread if extends_number else initial or reread,
            "alternate": alternate, "association": "uncertain" if not single_frontage and association == "target" else association,
            "readFromCrop": reread is not None and alternate is None, "cropRejected": rejected,
            "image": jpeg_data(crops[index], 480),
        })
    evidence = exclude_vehicle_plates(evidence, excluded_boxes)
    return {"number": suggested_number(evidence), "candidates": evidence,
            "excluded_boxes": excluded_boxes, "scene_clues": clues}


def recognize_house_numbers(photo, key):
    # Leave time within the browser's 65-second deadline to return the evidence already found.
    deadline = monotonic() + PHOTO_READ_SECONDS
    region = outlined_region(photo)
    if not key:
        local = find_local_number(photo) if region is None else None
        if local is None:
            raise VisionKeyRequired("This photo needs another check. Set OPENAI_API_KEY on the server or check the number manually.")
        number, bounds, crop = local
        clue = {"number": number, "alternate": None, "surface": "other", "association": "uncertain",
                "role": "other_text", "source": "local_ocr", "readFromCrop": True, "cropRejected": False,
                "box": [round(value * 1000 / side) for value, side in
                        zip(bounds, (*photo.size, *photo.size), strict=True)],
                "image": jpeg_data(crop, 480, 260)}
        return {"number": None, "candidates": [clue]}
    if region:
        try:
            marked = recognize_outlined_number(photo, region, key, deadline)
        except VisionError:
            LOG.warning("Outlined house-number read failed; continuing with the scene scan")
        else:
            if marked is not None:
                return marked
    primary = recognize_numbers(photo, key, deadline=deadline)
    detailed = recheck_small_inscription(photo, primary, key, deadline)
    if detailed is not None:
        return detailed
    if primary["number"] is not None or deadline - monotonic() < 12:
        return primary
    clues = primary["candidates"]
    if any(clue["readFromCrop"] and clue["role"] == "address_mark" and clue["association"] != "target"
           for clue in clues):
        return primary
    try:
        retry = recognize_numbers(photo, key, scan_model=RESCUE_MODEL, crop_model=RESCUE_MODEL,
                                  deadline=deadline, known_plate_boxes=primary["excluded_boxes"])
    except VisionError:
        LOG.warning("Additional house-number check failed; keeping the evidence from the first scan")
        return primary

    earlier = exclude_vehicle_plates(clues, retry["excluded_boxes"])
    previous_plates = {tuple(box) for box in primary["excluded_boxes"]}
    new_plate_regions = [pixel_box(box, photo.size) for box in retry["excluded_boxes"] if tuple(box) not in previous_plates]
    if new_plate_regions:
        # The retry may identify a plate that was visible in a primary evidence crop.
        def exposed(clue):
            region = evidence_region(photo, clue["box"])
            return any(box_overlap(region, plate) for plate in new_plate_regions)

        earlier = [clue for clue in earlier if not exposed(clue)]
        scene_clues = exclude_vehicle_plates(primary["scene_clues"], retry["excluded_boxes"])
        outside_marks = [clue for clue in scene_clues if clue["number"] and is_outside_target(clue) and exposed(clue)]
        if outside_marks:
            masked = mask_vehicle_plates(photo, retry["excluded_boxes"])
            earlier.extend({**clue, "alternate": None, "readFromCrop": False, "cropRejected": False,
                            "image": jpeg_data(masked.crop(evidence_region(photo, clue["box"])), 480)}
                           for clue in outside_marks)
    if retry["number"] is not None and not is_non_target_number(retry["number"], earlier):
        retry = recheck_small_inscription(photo, retry, key, deadline) or retry
    return preserve_retry_evidence(retry, earlier)
