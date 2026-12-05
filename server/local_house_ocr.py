"""Find a legible house-number candidate using the bundled offline OCR models."""

import logging
import re
from functools import cache
from math import ceil, floor
from pathlib import Path
from threading import Lock

from PIL import Image, ImageOps

LOG = logging.getLogger(__name__)
HOUSE_NUMBER = re.compile(r"([0-9]{1,8})\s*([A-Z])?")
NUMBER_PREFIX = re.compile(r"^(?:NO\.\s*|NO\s+|№\s*)")
ROAD_SUFFIX = re.compile(r"(?:JALAN|JLN\.?)\s+(?:.+?\s+)?(\d+)$", re.I)
ROAD_PLATE = re.compile(r"([0-9]{1,8}[A-Z]?)\s*[.·/‐‑–—-]\s*J\s*(\d+)\s*\.?$")
READ_CONFIDENCE = 0.92
_ocr_lock = Lock()


def normalize_number(number):
    if number is None:
        return None
    if isinstance(number, str):
        match = HOUSE_NUMBER.fullmatch(number.strip().upper())
        if match:
            digits, suffix = match.groups(default="")
            return digits + suffix
    raise ValueError("invalid house number")


@cache
def _reader():
    try:
        import rapidocr

        models = Path(rapidocr.__file__).with_name("models")
        detector = models / "PP-OCRv6_det_small.onnx"
        recognizer = models / "PP-OCRv6_rec_small.onnx"
        if not detector.is_file() or not recognizer.is_file():
            raise FileNotFoundError("bundled PP-OCRv6 models")
        return rapidocr.RapidOCR(params={
            "Det.model_path": str(detector),
            "Rec.model_path": str(recognizer),
            "Global.log_level": "error",
        })
    except Exception as error:
        LOG.warning("Local OCR could not load its bundled models (%s)", type(error).__name__)
        return None


def _read_text(photo, *, detect, recognize=True):
    # The shared engine keeps its models warm and mutates its run options per call.
    with _ocr_lock:
        engine = _reader()
        if engine is None:
            return None
        try:
            return engine(photo, use_det=detect, use_cls=False, use_rec=recognize)
        except Exception as error:
            LOG.warning("Local OCR could not read the photo (%s)", type(error).__name__)
            return None


def warm_local_ocr():
    blank = Image.new("RGB", (96, 48), "white")
    _read_text(blank, detect=True)
    _read_text(blank, detect=False)


def _box_bounds(box):
    xs, ys = zip(*box, strict=True)
    return floor(min(xs)), floor(min(ys)), ceil(max(xs)), ceil(max(ys))


def parse_street_plate(text, street=""):
    label = NUMBER_PREFIX.sub("", text.strip().upper())
    compound = ROAD_PLATE.fullmatch(label)
    if compound:
        road = ROAD_SUFFIX.fullmatch(street)
        if not road or compound[2] != road[1]:
            raise ValueError("the road code does not match")
        return compound[1], True
    return normalize_number(label), False


def detected_lines(photo):
    scan = _read_text(photo, detect=True)
    if scan is None or scan.boxes is None or not scan.txts:
        return []
    return list(zip(scan.txts, scan.scores, scan.boxes, strict=True))


def detected_boxes(photo):
    scan = _read_text(photo, detect=True, recognize=False)
    if scan is None or scan.boxes is None:
        return []
    return [_box_bounds(box) for box in scan.boxes]


def recognize_line_with_score(photo):
    scan = _read_text(photo, detect=False)
    if scan is not None and scan.txts and len(scan.txts) == 1:
        return scan.txts[0], float(scan.scores[0])
    return None, 0.0


def recognize_line(photo):
    text, score = recognize_line_with_score(photo)
    if score >= READ_CONFIDENCE:
        return text


def find_local_number(photo, *, street=""):
    lines = detected_lines(photo)
    numeric = [index for index, (text, _, _) in enumerate(lines) if re.search(r"[0-9]", text)]
    if len(numeric) != 1:
        return None
    return read_line(photo, lines, numeric[0], street)


def read_line(photo, lines, index, street, *, check_color_detail=False, parse_plate=parse_street_plate, require_literal=False):
    text, score, box = lines[index]
    def literal(value):
        return "".join(value.upper().translate(str.maketrans("‐‑–—", "----")).split())
    expected = literal(text) if require_literal else None
    try:
        number, compound = parse_plate(text, street)
    except ValueError:
        return None
    if score < (.88 if compound else READ_CONFIDENCE):
        return None

    x0, y0, x1, y1 = _box_bounds(box)
    width, height = photo.size
    bounds = max(0, x0), max(0, y0), min(width, x1), min(height, y1)
    if bounds[0] >= bounds[2] or bounds[1] >= bounds[3]:
        return None

    # A separate OCR line beside the digits may be part of the same sign or vehicle plate.
    text_height = y1 - y0
    for other_index, (_, _, other_box) in enumerate(lines):
        if index == other_index:
            continue
        left, top, right, bottom = _box_bounds(other_box)
        if max(x0 - right, left - x1) <= text_height and max(y0 - bottom, top - y1) <= text_height:
            return None

    pad = max(2, ceil(text_height * .2))
    crop = photo.crop((max(0, x0 - pad), max(0, y0 - pad), min(width, x1 + pad), min(height, y1 + pad)))
    gray = ImageOps.autocontrast(ImageOps.grayscale(crop), cutoff=2).convert("RGB")
    views = [ImageOps.contain(view, (200, 200), Image.Resampling.LANCZOS)
             for view in ((gray, crop) if compound else (gray,))]
    if check_color_detail:
        # Painted or raised digits can lose their edges in the grayscale enlargement.
        margin = max(1, round(text_height * .05))
        views.append(photo.crop((max(0, x0 - margin), max(0, y0 - margin),
                                 min(width, x1 + margin), min(height, y1 + margin))))
    agreed = False
    for view in views:
        reread = _read_text(view, detect=False)
        if reread is None or not reread.txts or len(reread.txts) != 1 or reread.scores[0] < READ_CONFIDENCE:
            continue
        try:
            if parse_plate(reread.txts[0], street) == (number, compound) and (
                    expected is None or literal(reread.txts[0]) == expected):
                agreed = True
                if not check_color_detail:
                    break
            elif check_color_detail:
                return None
        except ValueError:
            continue
    if agreed:
        return number, bounds, crop
    if compound and score >= READ_CONFIDENCE:
        scene = ImageOps.autocontrast(ImageOps.grayscale(photo)).convert("RGB")
        second = _read_text(scene, detect=True)
        if second and second.boxes is not None and second.txts:
            numeric_lines = [(line, confidence, box) for line, confidence, box
                             in zip(second.txts, second.scores, second.boxes, strict=True) if re.search(r"[0-9]", line)]
            if len(numeric_lines) == 1:
                text, confidence, box = numeric_lines[0]
                left, top, right, bottom = _box_bounds(box)
                overlaps = max(x0, left) < min(x1, right) and max(y0, top) < min(y1, bottom)
                try:
                    if (overlaps and confidence >= READ_CONFIDENCE and parse_plate(text, street) == (number, True)
                            and (expected is None or literal(text) == expected)):
                        return number, bounds, crop
                except ValueError:
                    pass
    return None


def find_facade_numbers(photo, street, *, check_color_detail=False):
    lines = detected_lines(photo)
    for index, (text, _, _) in enumerate(lines):
        try:
            _, coded = parse_street_plate(text, street)
        except ValueError:
            continue
        reading = read_line(photo, lines, index, street, check_color_detail=check_color_detail)
        if reading:
            number, bounds, _ = reading
            yield number, bounds, coded, text.strip()
