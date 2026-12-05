"""Import licensed facade imagery and serve its local, read-only lookup index."""

import argparse
import base64
import hashlib
import json
import logging
import os
import sqlite3
from collections import defaultdict
from contextlib import ExitStack, closing
from datetime import datetime
from io import BytesIO
from itertools import combinations
from math import atan2, cos, degrees, isfinite, radians, sin, tan
from pathlib import Path
from threading import Lock
from time import monotonic

from PIL import Image, ImageOps
from shapely import transform
from shapely.geometry import LineString, MultiLineString, Point
from shapely.ops import nearest_points

from street_view_geometry import project_road
from entrance_review import survey_area
from facade_scan_agent import drive_scan
from local_house_ocr import _reader, find_facade_numbers, parse_street_plate
from street_capture_ocr import frontage_views, street_captures

DEFAULT_INDEX = Path(__file__).resolve().parent.parent / ".addresses" / "facades.sqlite3"
DEFAULT_BATCH_ROOT = DEFAULT_INDEX.with_name("facade-batches")
CAPTURE_ROOT = DEFAULT_INDEX.parent.parent / "captures"
MAX_SCAN_FRAMES = 48
SCAN_SECONDS = 35
MATCH_GEOMETRY_VERSION = 2
LOG = logging.getLogger(__name__)
_scan_lock = Lock()
SCHEMA = """
CREATE TABLE IF NOT EXISTS facade_batches (
    postcode TEXT, street TEXT, scanned INTEGER, PRIMARY KEY (postcode, street)
);
CREATE TABLE IF NOT EXISTS facade_matches (
    postcode TEXT, street TEXT, number TEXT, result TEXT NOT NULL,
    PRIMARY KEY (postcode, street, number)
);
"""
FRAME_CACHE = """
CREATE TABLE IF NOT EXISTS facade_frame_reads (
    identity TEXT PRIMARY KEY, revision TEXT NOT NULL, readings TEXT NOT NULL
)
"""


def index_path():
    return Path(os.environ.get("ALAMAT_FACADE_INDEX") or DEFAULT_INDEX).expanduser()


def road_scope(street):
    coverage, streets, roads, buildings, _ = survey_area()
    if not any(street == entry["name"] for entry in streets):
        raise ValueError("Use a canonical street name from the pilot survey.")
    road = MultiLineString([item["coordinates"] for item in roads if item["name"] == street])
    return (coverage["postcode"], *project_road(road, buildings))


def numeric(value, field, low, high):
    if type(value) not in (float, int) or not low <= value <= high or not isfinite(value):
        raise ValueError(f"Invalid {field}.")
    return value


def timestamp(value):
    try:
        instant = datetime.fromisoformat(value)
        if instant.utcoffset() is not None:
            return instant.isoformat(timespec="seconds")
    except (ValueError, TypeError):
        pass
    raise ValueError("capturedAt must include a timezone.")


def load_frames(manifest, road, project, *, skip_invalid=False):
    records = manifest["frames"]
    if not isinstance(records, list) or not records:
        raise ValueError("The batch must contain frames.")
    frames = []
    for record in records:
        try:
            frames.append(frame_metadata(record, road, project))
        except (KeyError, TypeError, ValueError):
            if not skip_invalid:
                raise
    return sorted(frames, key=lambda frame: road.project(frame["point"]))


def frame_metadata(record, road, project):
    if not isinstance(record["file"], str) or not record["file"]:
        raise ValueError("Use an image filename for each frame.")
    lng = numeric(record["lng"], "lng", -180, 180)
    lat = numeric(record["lat"], "lat", -90, 90)
    point = Point(project(lng, lat))
    if road.distance(point) > 8:
        raise ValueError("A frame is outside the surveyed street corridor.")
    kind = record.get("projection", "perspective")
    if kind not in ("perspective", "equirectangular", "unlocated"):
        raise ValueError("Unknown image projection.")
    if kind == "unlocated":
        return {"point": point, "filename": record["file"], "kind": kind, "heading": None,
                "pitch": None, "fov": None, "road_heading": None, "capturedAt": timestamp(record["capturedAt"]),
                "credit": record.get("credit")}
    heading = numeric(record["heading"], "heading", 0, 360)
    pitch = numeric(record.get("pitch", 0), "pitch", -45, 45)
    if kind == "equirectangular":
        # A level sphere uses the azimuth at its horizontal center.
        if pitch != 0:
            raise ValueError("Level the panorama before import.")
        line = min(road.geoms, key=lambda part: part.distance(point))
        station = line.project(point)
        a, b = line.interpolate(max(0, station - 2)), line.interpolate(station + 2)
        road_heading = degrees(atan2(b.x - a.x, b.y - a.y))
        fov = None
    else:
        road_heading = None
        fov = numeric(record["fov"], "horizontal fov", 25, 120)
    return {"point": point, "filename": record["file"], "kind": kind, "heading": heading, "pitch": pitch,
            "road_heading": road_heading, "fov": fov, "capturedAt": timestamp(record["capturedAt"]),
            **({"credit": record["credit"]} if record.get("credit") else {})}


def jpeg_image(photo):
    with BytesIO() as output:
        photo.save(output, format="JPEG", quality=86)
        return "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode("ascii")


def preview(image, bounds):
    x0, y0, x1, y1 = bounds
    width, height = image.size
    span = max((x1 - x0) * 12, width * .42)
    center_x, center_y = (x0 + x1) / 2, (y0 + y1) / 2
    left, right = max(0, round(center_x - span / 2)), min(width, round(center_x + span / 2))
    top, bottom = max(0, round(center_y - span * .36)), min(height, round(center_y + span * .36))
    photo = image.crop((left, top, right, bottom))
    photo.thumbnail((1000, 740))
    margin = max(3, round((y1 - y0) * .22))
    detail = image.crop((max(0, int(x0) - margin), max(0, int(y0) - margin),
                         min(width, round(x1) + margin), min(height, round(y1) + margin)))
    detail.thumbnail((480, 220))
    return {
        "image": jpeg_image(photo),
        "detail": jpeg_image(detail),
        "box": [(x0 - left) / (right - left), (y0 - top) / (bottom - top), (x1 - x0) / (right - left), (y1 - y0) / (bottom - top)],
    }


def windows(image, frame):
    if frame["kind"] == "equirectangular":
        yield from frontage_views(image, {"panorama_heading": frame["heading"], "road_heading": frame["road_heading"]})
        return
    width, height = image.size
    # Overlapping crops preserve small plates on neighboring facades.
    span, high = max(width // 2, 512), max(height // 2, 400)
    span, high = min(span, width), min(high, height)
    for top in sorted({0, (height - high) // 2, height - high}):
        for left in sorted({0, (width - span) // 2, width - span}):
            yield image.crop((left, top, left + span, top + high)), left, top


def bearing(image, frame, x, y):
    if frame["kind"] == "unlocated":
        return None
    if frame["kind"] == "equirectangular":
        return frame["heading"] + 360 * x / image.width - 180
    focal = image.width / (2 * tan(radians(frame["fov"] / 2)))
    pitch = radians(frame["pitch"])
    forward = cos(pitch) + (y - image.height / 2) / focal * sin(pitch)
    return frame["heading"] + degrees(atan2((x - image.width / 2) / focal, forward))


def read_frame(root, frame, street, *, vision_deadline=None):
    path = (root / frame["filename"]).resolve()
    if not path.is_relative_to(root) or path.stat().st_size > 60_000_000:
        raise ValueError("Use a local image in the batch folder, up to 60 MB.")
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    with Image.open(BytesIO(data)) as source:
        if source.format not in ("JPEG", "PNG") or not 400 <= source.width <= 8192 or not 300 <= source.height <= 8192:
            raise ValueError("Use an original JPEG or PNG, up to 8192 pixels per side.")
        image = ImageOps.exif_transpose(source).convert("RGB")
    if frame["kind"] == "equirectangular" and abs(image.width - 2 * image.height) > 2:
        raise ValueError("A full panorama needs a 2:1 image.")
    readings = []
    for window, left, top in windows(image, frame):
        scale = max(1, 1000 / window.width)
        enlarged = window.resize((round(window.width * scale), round(window.height * scale)), Image.Resampling.LANCZOS)
        for number, (x0, y0, x1, y1), coded, literal in find_facade_numbers(enlarged, street):
            # A crop through the leading digits can still leave a valid street suffix.
            margin = max(8, (y1 - y0) / 2)
            if min(x0, enlarged.width - x1, y0, enlarged.height - y1) < margin:
                continue
            xscale, yscale = window.width / enlarged.width, window.height / enlarged.height
            box = (x0 * xscale, y0 * yscale, x1 * xscale, y1 * yscale)
            x, y = left + (box[0] + box[2]) / 2, top + (box[1] + box[3]) / 2
            angle = bearing(image, frame, x, y)
            if angle is not None:
                angle %= 360
            if any(item["number"] == number and (angle is None or abs((angle - item["heading"] + 180) % 360 - 180) < 2)
                   for item in readings):
                continue
            if frame["kind"] != "equirectangular":
                evidence = preview(image, (box[0] + left, box[1] + top, box[2] + left, box[3] + top))
            else:
                evidence = preview(window, box)
            readings.append({"number": number, "point": frame["point"], "heading": angle, "coded": coded,
                             "digest": digest, "capturedAt": frame["capturedAt"], "literal": literal,
                             **({"credit": frame["credit"]} if frame.get("credit") else {}),
                             "pose": {"heading": frame["heading"], "pitch": frame["pitch"], "fov": frame["fov"],
                                      "projection": frame["kind"]}, **evidence})
    if vision_deadline is not None and frame["kind"] != "equirectangular" and (
            frame["kind"] == "unlocated" or not any(item["coded"] for item in readings)):
        from facade_transcription import blind_transcribe
        from house_number_vision import VisionError

        key = os.environ.get("OPENAI_API_KEY", "").strip()
        if key and monotonic() < vision_deadline:
            try:
                mark = blind_transcribe(image, key, deadline=vision_deadline)
                if mark and mark["agrees"] and mark["surface"] != "other":
                    number, _ = parse_street_plate(mark["text"], street)
                    x0, y0, x1, y1 = mark["box"]
                    readings = [item for item in readings if item["number"] != number]
                    aim = bearing(image, frame, (x0 + x1) / 2, (y0 + y1) / 2)
                    readings.append({
                        "number": number, "point": frame["point"], "coded": False, "physical": True,
                        "digest": digest, "capturedAt": frame["capturedAt"], "literal": mark["text"],
                        **({"appearance": mark["appearance"]} if mark.get("appearance") else {}),
                        **({"credit": frame["credit"]} if frame.get("credit") else {}),
                        "heading": aim % 360 if aim is not None else None,
                        "pose": {"heading": frame["heading"], "pitch": frame["pitch"], "fov": frame["fov"], "projection": frame["kind"]},
                        **preview(image, mark["box"]),
                    })
            except (ValueError, VisionError):
                pass
    return readings


def ray(reading):
    angle = radians(reading["heading"])
    point = reading["point"]
    return LineString([point, (point.x + sin(angle) * 30, point.y + cos(angle) * 30)])


def clear_street_crossing(camera, sightline, road, approach):
    crossing = road.intersection(sightline).difference(camera.buffer(1))
    if crossing.is_empty:
        return True
    # A camera can be across the carriageway from the door. Reject extra crossings and branches.
    return (crossing.geom_type == "Point" and crossing.distance(camera) <= 12
            and min(road.geoms, key=lambda line: line.distance(approach)).distance(crossing) < .05)


def outline_uncertain(point, footprints):
    near = sorted((shape for shape in footprints if shape.distance(point) <= 7), key=lambda shape: shape.distance(point))
    return (not near or len(near) > 1 and near[1].distance(point) - near[0].distance(point) < 1
            or near[0].contains(point) and near[0].boundary.distance(point) > 1)


def entrance_pair(first, second, road, footprints, *, allow_uncertain_outline=False):
    a, b = first["point"], second["point"]
    if (first["digest"] == second["digest"] or a.distance(b) < 3
            or first.get("pano") and first["pano"] == second.get("pano")):
        return None
    if abs(sin(radians(first["heading"] - second["heading"]))) < sin(radians(15)):
        return None
    point = ray(first).intersection(ray(second))
    if point.geom_type != "Point" or point.is_empty or not 2 <= road.distance(point) <= 20:
        return None
    if min(a.distance(point), b.distance(point)) < 2:
        return None
    approach = nearest_points(road, point)[0]
    sights = [LineString([camera, point]) for camera in (a, b)]
    if any(not clear_street_crossing(camera, sight, road, approach) for camera, sight in zip((a, b), sights)):
        return None
    # The same frontage must be visible from both cameras, with a clear path to the street.
    near = sorted((shape for shape in footprints if shape.distance(point) <= 7), key=lambda shape: shape.distance(point))
    uncertain = outline_uncertain(point, near)
    if uncertain and not allow_uncertain_outline:
        return None
    arrival = LineString([approach, point])
    sightlines = [arrival, *sights]
    # When the footprint boundary itself is in dispute, the last few metres at
    # the gate need independent visual corroboration. Keep intervening buildings opaque.
    if uncertain:
        approach_zone = point.buffer(3)
        blocked = any(shape.intersects(line.difference(approach_zone)) for shape in footprints for line in sightlines)
    else:
        blocked = any(shape.intersects(line) for shape in footprints if shape is not near[0] for line in sightlines)
    if blocked:
        return None
    return point


def match_readings(readings, road, footprints, coordinate, source, street, *, allow_plain=False, require_literal=False,
                   allow_uncertain_outline=False):
    # An isolated number on a vehicle or movable object can only narrow the search.
    coded = [item for item in readings if item["coded"] or item.get("physical") or allow_plain]
    located = [item for item in coded if item["heading"] is not None]
    pairs = []
    for first, second in combinations(located, 2):
        if require_literal and plate_literal(first) != plate_literal(second):
            continue
        point = entrance_pair(first, second, road, footprints, allow_uncertain_outline=allow_uncertain_outline)
        if point is not None:
            pairs.append((point, first, second))
    if not pairs:
        result = {"status": "needs_evidence"}
        if len(coded) == 1 or any(item["heading"] is None for item in coded):
            photo = max(coded, key=lambda item: bool(item.get("appearance")))
            result["plate"] = {"source": photo.get("source", source), "photos": [{
                key: photo[key] for key in ("image", "detail", "box", "capturedAt", "credit", "source") if key in photo
            }], **{key: photo[key] for key in ("literal", "appearance") if key in photo}}
        return result
    point, first, second = max(pairs, key=lambda pair: sum(mark.get("gateHeading") is not None for mark in pair[1:])) \
        if require_literal else pairs[0]
    if (any(point.distance(item) > 2 for item, _, _ in pairs) or any(ray(item).distance(point) > 2 for item in located)
            or require_literal and any(plate_literal(item) != plate_literal(first) for item in located)):
        return {"status": "ambiguous"}
    if not first.get("appearance") and second.get("appearance"):
        first, second = second, first
    evidence = [
        {**{key: item[key] for key in ("image", "detail", "box", "heading", "capturedAt", "literal", "credit", "source", "capture") if key in item},
         "camera": coordinate(item["point"]),
         "pose": item.get("pose")}
        for item in (first, second)
    ]
    appearance = next((item["appearance"] for item in (first, second) if item.get("appearance")), None)
    literal = first.get("literal") or second.get("literal")
    return {"status": "matched", "entrance": coordinate(point), "approachStreet": street,
            "facade": {"source": " · ".join(dict.fromkeys(item.get("source", source) for item in (first, second))),
                       "photos": evidence,
                       **({"literal": literal} if literal else {}),
                       **({"appearance": appearance} if appearance else {})}}


def plate_literal(mark):
    return "".join(mark.get("literal", "").upper().translate(str.maketrans("‐‑–—", "----")).split())


def describe_matched_facade(number, street, facade, deadline):
    """Describe a matched scene only if blind reading locates the same fixed mark."""
    from facade_transcription import blind_transcribe
    from house_number_vision import VisionError

    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key or monotonic() >= deadline or facade.get("appearance"):
        return facade
    view = facade["photos"][0]
    try:
        with Image.open(BytesIO(base64.b64decode(view["image"].split(",", 1)[1]))) as image:
            mark = blind_transcribe(image.convert("RGB"), key, deadline=deadline)
            if not mark or not mark["agrees"] or not mark.get("appearance") or mark["surface"] == "other":
                return facade
            observed, _ = parse_street_plate(mark["text"], street)
            x0, y0, x1, y1 = mark["box"]
            left, top, width, height = view["box"]
            if (observed == number and left <= (x0 + x1) / (2 * image.width) <= left + width
                    and top <= (y0 + y1) / (2 * image.height) <= top + height):
                return {**facade, "appearance": mark["appearance"], "literal": mark["text"]}
    except (KeyError, OSError, ValueError, VisionError):
        pass
    return facade


def check_plain_facade(number, facade, deadline):
    """Use two independent vision reads to reject incidental plain numbers."""
    from house_number_vision import VisionError, recognize_numbers

    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key or monotonic() >= deadline:
        return False
    for view in facade["photos"]:
        window = monotonic() + 7
        try:
            with Image.open(BytesIO(base64.b64decode(view["image"].split(",", 1)[1]))) as image:
                read = recognize_numbers(image.convert("RGB"), key, deadline=min(window, deadline))
        except (OSError, ValueError, VisionError):
            return False
        left, top, width, height = view["box"]
        def same_mark(clue):
            x1, y1, x2, y2 = (item / 1000 for item in clue["box"])
            return max(left, x1) < min(left + width, x2) and max(top, y1) < min(top + height, y2)

        if read.get("number") != number or not any(
            clue["number"] == number and same_mark(clue) and clue.get("readFromCrop") and clue["association"] == "target"
            and clue["surface"] in {"plaque", "pillar", "wall", "door", "gate", "mailbox"}
            for clue in read["candidates"]
        ):
            return False
    return True


def read_manifest(manifest_path):
    manifest = json.loads(manifest_path.read_text())
    if not isinstance(manifest, dict) or not isinstance(manifest.get("street"), str):
        raise ValueError("Provide a canonical street name.")
    source = manifest["source"]
    if not isinstance(source, str) or not source.strip() or len(source) > 180:
        raise ValueError("Provide a short source and attribution.")
    if manifest["permission"] not in ("owned", "licensed"):
        raise ValueError("Confirm permission to analyze and display this batch.")
    return manifest


def authorized_frames(street, postcode, road, project, geographic_road=None):
    root = Path(os.environ.get("ALAMAT_FACADE_BATCH_ROOT") or DEFAULT_BATCH_ROOT).expanduser().resolve()
    batches = []
    for path in sorted(root.glob("*/batch.json")):
        try:
            if not path.resolve().is_relative_to(root) or path.stat().st_size > 1_000_000:
                continue
            manifest = read_manifest(path)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if manifest["street"] == street and manifest.get("postcode", postcode) == postcode:
            batches.append((path.parent.resolve(), manifest))
    frames = []
    for folder, manifest in batches:
        try:
            frames.extend((folder, manifest["source"], frame) for frame in load_frames(manifest, road, project, skip_invalid=True))
        except (ValueError, KeyError, TypeError):
            continue
    if geographic_road is not None:
        for _, photo, properties in street_captures(CAPTURE_ROOT, street, geographic_road):
            sphere = properties.get("projection") == "equirectangular"
            record = {
                "file": photo.name, "lng": properties["lon"], "lat": properties["lat"],
                "heading": properties["panorama_heading" if sphere else "heading"],
                "pitch": 0 if sphere else properties["pitch"],
                "fov": properties.get("fov"), "projection": "equirectangular" if sphere else "perspective",
                "capturedAt": properties["capturedAt"],
            }
            try:
                frames.append((photo.parent.resolve(), properties["source"], frame_metadata(record, road, project)))
            except (ValueError, KeyError, TypeError):
                continue
    return frames


def scan_nearby(street, number, postcode, anchor=None, *, area=None, scope=None, references=(), strategy="balanced",
                cancelled=None, allow_vision=False, record_view=None, report_agent=None):
    """Read available original frames in street order around a nearby door."""
    if scope is None:
        local_postcode, road, project, coordinate, footprints = road_scope(street)
        _, _, roads, _, _ = survey_area()
        geographic_road = MultiLineString([item["coordinates"] for item in roads if item["name"] == street])
    else:
        local_postcode, road, project, coordinate, footprints = scope
        geographic_road = None
    if postcode != local_postcode:
        return None
    station = road.project(Point(project(anchor["lng"], anchor["lat"]))) if anchor else road.length / 2
    frames = authorized_frames(street, postcode, road, project, geographic_road)
    if area is not None:
        neighborhood = transform(area, project, interleaved=False).buffer(31)
        frames = [entry for entry in frames if neighborhood.covers(entry[2]["point"])]
    frames = list({(folder, json.dumps({**frame, "point": list(frame["point"].coords[0])},
                                      sort_keys=True)): (folder, source, frame)
                   for folder, source, frame in frames}.values())
    direction, station = scan_direction(number, references, road, project, station) if strategy == "neighbor_first" else (0, station)
    frames.sort(key=lambda entry: search_priority(road.project(entry[2]["point"]), station, direction))
    if not frames:
        return {"status": "no_coverage", "scanned": 0}
    acquired = _scan_lock.acquire(timeout=25) if cancelled else _scan_lock.acquire(blocking=False)
    if not acquired:
        return {"status": "scan_busy", "scanned": 0}
    try:
        return scan_frames(frames, street, number, road, footprints, project, coordinate,
                              strategy=strategy, cancelled=cancelled, allow_vision=allow_vision,
                              station=station, direction=direction, record_view=record_view,
                              report_agent=report_agent)
    finally:
        _scan_lock.release()


def search_priority(position, station, direction):
    offset = position - station
    return abs(offset) + (12 if direction and direction * offset < 0 else 0)


def scan_direction(number, references, road, project, default):
    if not number or not number.isdigit():
        return 0, default
    target = int(number)
    line = min(road.geoms, key=lambda part: part.distance(road.interpolate(default))) if hasattr(road, "geoms") else road
    observed = []
    for item in references:
        if not item["number"].isdigit() or int(item["number"]) % 2 != target % 2:
            continue
        location = Point(project(*item["point"]))
        along = line.project(location)
        before = line.interpolate(max(0, along - 1))
        after = line.interpolate(min(line.length, along + 1))
        side = (after.x - before.x) * (location.y - before.y) - (after.y - before.y) * (location.x - before.x)
        if 2 <= line.distance(location) <= 28 and side:
            observed.append((int(item["number"]), road.project(location), side))
    observed.sort(key=lambda item: abs(item[0] - target))
    if len(observed) < 2:
        return 0, observed[0][1] if observed else default
    (near, station, side), (other, along, other_side) = observed[:2]
    if side * other_side < 0:
        return 0, default
    spacing = abs(station - along) / (abs(near - other) / 2) if near != other else 0
    if not 3 <= spacing <= 18:
        return 0, default
    return (target - near) * (station - along) * (near - other), station


def cached_frame(db, folder, source, frame, street, can_scan, require_scan):
    path = (folder / frame["filename"]).resolve()
    if not path.is_relative_to(folder):
        raise ValueError("Use a local image in the batch folder.")
    stat = path.stat()
    pose = {**frame, "point": list(frame["point"].coords[0])}
    identity = json.dumps([str(path), source, street, pose], sort_keys=True)
    revision = f"1:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}"
    if db is not None:
        try:
            row = db.execute("SELECT readings FROM facade_frame_reads WHERE identity = ? AND revision = ?",
                             (identity, revision)).fetchone()
            if row:
                return [{**item, "point": Point(item["point"])} for item in json.loads(row[0])]
        except (sqlite3.Error, ValueError, KeyError, TypeError):
            LOG.debug("Reading facade cache failed", exc_info=True)
    if not can_scan:
        return None
    require_scan()
    if _reader() is None:
        return None
    readings = read_frame(folder, frame, street)
    if db is not None:
        encoded = json.dumps([{**item, "point": list(item["point"].coords[0])} for item in readings])
        try:
            with db:
                db.execute("INSERT OR REPLACE INTO facade_frame_reads VALUES (?, ?, ?)", (identity, revision, encoded))
        except sqlite3.Error:
            LOG.debug("Writing facade cache failed", exc_info=True)
    return readings


def scan_frames(frames, street, number, road, footprints, project, coordinate, *, strategy="balanced",
                cancelled=None, allow_vision=False, station=0, direction=0, record_view=None, report_agent=None):
    deadline = monotonic() + SCAN_SECONDS
    key = os.environ.get("OPENAI_API_KEY", "").strip() if allow_vision else ""
    steps = scan_steps(frames, street, number, road, footprints, project, coordinate, deadline,
                       strategy, cancelled, allow_vision, station, direction, key, record_view)
    try:
        return drive_scan(steps, number, deadline, key, report_agent)
    finally:
        steps.close()


def scan_options(pending, view_ids, road, station, previous_camera):
    offsets = [round(road.project(frame["point"]) - station) for _, _, frame in pending]
    indexes = list(range(min(3, len(pending))))
    if offsets and offsets[0] != 0:
        opposite = next((i for i, offset in enumerate(offsets) if offset * offsets[0] < 0), None)
        if opposite is not None and opposite not in indexes:
            indexes.append(opposite)
    return [{"view": view_ids[id(pending[i])], "offsetMeters": offsets[i], "recommended": i == 0,
             "differentCamera": previous_camera is None or previous_camera.distance(pending[i][2]["point"]) >= 3,
             "canEnlarge": False}
            for i in indexes]


def scan_steps(frames, street, number, road, footprints, project, coordinate, deadline,
               strategy, cancelled, allow_vision, station, direction, key, record_view):
    scanned = 0
    new_reads = 0
    vision_positions = set()
    last_view = None
    previous_camera = None
    previous_entry = None
    previous_enlargeable = False
    view_ids = {id(entry): index for index, entry in enumerate(frames, 1)}

    def require_scan():
        nonlocal new_reads
        new_reads += 1

    observed_views = {}
    database = index_path()
    with ExitStack() as resources:
        try:
            database.parent.mkdir(parents=True, exist_ok=True)
            db = resources.enter_context(closing(sqlite3.connect(database, timeout=1)))
            db.execute(FRAME_CACHE)
        except (OSError, sqlite3.Error) as error:
            LOG.warning("Facade OCR cache unavailable: %s", type(error).__name__)
            db = None
        pending = list(frames)
        matched_anchors = {}
        while pending or previous_enlargeable:
            if monotonic() >= deadline or cancelled and cancelled.is_set():
                break
            options = scan_options(pending, view_ids, road, station, previous_camera)
            if previous_enlargeable:
                options.append({"view": last_view["view"], "canEnlarge": True, "repeat": True})
            choice = yield {"views": options,
                            "lastView": last_view, "consistentNeighbors": sorted(matched_anchors),
                            "direction": 1 if direction > 0 else -1 if direction < 0 else 0}
            if monotonic() >= deadline or cancelled and cancelled.is_set():
                break
            if choice is None and not pending:
                break
            view, enlarge = choice if choice is not None else (view_ids[id(pending[0])], True)
            repeated = previous_enlargeable and view == last_view["view"]
            previous_enlargeable = False
            if repeated:
                folder, source, frame = previous_entry
                observed = observed_views[view]
            else:
                index = next(i for i, entry in enumerate(pending) if view_ids[id(entry)] == view)
                previous_entry = pending.pop(index)
                folder, source, frame = previous_entry
                try:
                    observed = cached_frame(db, folder, source, frame, street, new_reads < MAX_SCAN_FRAMES, require_scan)
                except (OSError, ValueError, TypeError, Image.DecompressionBombError):
                    observed = None
                if observed is None:
                    last_view = {"view": view, "unavailable": True, "readings": []}
                    continue
                scanned += 1
            camera = tuple(frame["point"].coords[0])
            useful_view = (frame["kind"] == "perspective" and not any(item["coded"] for item in observed)
                           or frame["kind"] == "unlocated" and (not observed or any(
                               not item["coded"] and (number is None or item["number"] == number) for item in observed
                           )))
            eligible = (bool(key) and len(vision_positions) < 2 and camera not in vision_positions
                        and useful_view and monotonic() + 3 < deadline)
            reread = enlarge and eligible
            if reread:
                vision_positions.add(camera)
                try:
                    observed = read_frame(folder, frame, street, vision_deadline=min(deadline, monotonic() + 9))
                except (OSError, ValueError, Image.DecompressionBombError):
                    pass
            previous_enlargeable = eligible and not enlarge and not repeated
            previous_camera = frame["point"]
            last_view = {
                "view": view, "enlarged": bool(reread),
                "readings": sorted({item.get("literal") or item["number"] for item in observed
                                    if item["coded"] or item.get("physical")}),
            }
            if record_view:
                record_view({**last_view, "camera": coordinate(previous_camera)})
            affected = {item["number"] for item in (*observed_views.get(view, ()), *observed)}
            observed_views[view] = [{**item, "source": source} for item in observed]
            for observed_number in affected - {number} if number else ():
                group = [item for entries in observed_views.values() for item in entries
                         if item["number"] == observed_number]
                if len(group) >= 2:
                    match = match_readings(group, road, footprints, coordinate, source, street)
                    if match["status"] == "matched":
                        door = match["entrance"]
                        matched_anchors[observed_number] = {"number": observed_number, "point": [door["lng"], door["lat"]]}
                    else:
                        matched_anchors.pop(observed_number, None)
                elif observed_number in matched_anchors:
                    del matched_anchors[observed_number]
            if len(matched_anchors) >= 2 or (strategy == "neighbor_first" and matched_anchors):
                direction, station = scan_direction(number, matched_anchors.values(), road, project, road.project(frame["point"]))
                pending.sort(key=lambda entry: search_priority(road.project(entry[2]["point"]), station, direction))

    readings = defaultdict(list)
    for entries in observed_views.values():
        for item in entries:
            readings[item["number"]].append(item)
    results = {observed: match_readings(items, road, footprints, coordinate, "", street)
               for observed, items in readings.items()}
    reject_colliding_locations(results, lambda p: Point(project(p["lng"], p["lat"])))
    if scanned != len(frames):
        clue = results.get(number, {}).get("plate") or results.get(number, {}).get("facade")
        clues = scan_plate_clues(results, number, include_matches=True)
        return {"status": "scan_incomplete", "street": street, "scanned": scanned, "observed": sorted(results),
                **({"plate": clue} if clue else {}), **({"plateClues": clues} if clues else {})}
    vision_deadline = min(deadline + 10, monotonic() + 14)
    # Try an independent crop read only after geometry has narrowed the plausible plain plates.
    if allow_vision:
        for observed in sorted(results, key=lambda value: value != number):
            if monotonic() >= vision_deadline or cancelled and cancelled.is_set():
                break
            if results[observed]["status"] != "needs_evidence" or not any(not item["coded"] for item in readings[observed]):
                continue
            proposed = match_readings(readings[observed], road, footprints, coordinate, "", street, allow_plain=True)
            if proposed["status"] == "matched" and check_plain_facade(observed, proposed["facade"], vision_deadline):
                results[observed] = proposed
    reject_colliding_locations(results, lambda p: Point(project(p["lng"], p["lat"])))
    references = matched_references(results.items(), exclude=number)
    result = results.get(number, {"status": "matched" if number is None and references else "not_found"})
    clues = scan_plate_clues(results, number)
    return {**result, "street": street, "scanned": scanned, **({"references": references} if references else {}),
            **({"plateClues": clues} if clues else {}),
            "observed": sorted(results), "matches": {key: value for key, value in results.items() if value["status"] == "matched"}}


def scan_plate_clues(results, number, *, include_matches=False):
    if number is not None:
        return []
    return [{"number": label, "plate": plate} for label, value in results.items()
            if (plate := value.get("plate") or (value.get("facade") if include_matches else None))][:12]


def matched_references(results, *, exclude=None):
    return [{"number": number, "point": [res["entrance"]["lng"], res["entrance"]["lat"]], "source": "facade"}
            for number, res in results if number != exclude and res["status"] == "matched"]


def checked_index_match(data, street):
    result = json.loads(data)
    version = result.pop("geometryVersion", None)
    if result["status"] != "matched" or version == MATCH_GEOMETRY_VERSION:
        return result
    try:
        _, road, project, _, footprints = road_scope(street)
        readings = [{"point": Point(project(photo["camera"]["lng"], photo["camera"]["lat"])),
                     "heading": photo["heading"], "digest": index}
                    for index, photo in enumerate(result["facade"]["photos"])]
        first, second = readings
        entrance = result["entrance"]
        saved = Point(project(entrance["lng"], entrance["lat"]))
        checked = entrance_pair(first, second, road, footprints)
        if checked is not None and checked.distance(saved) <= 2:
            return result
    except (KeyError, TypeError, ValueError):
        pass
    return {"status": "needs_evidence"}


def facade_references(street, postcode):
    path = index_path()
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'facade_matches'").fetchone():
            return []
        rows = db.execute("SELECT number, result FROM facade_matches WHERE postcode = ? AND street = ?",
                          (postcode, street))
        return matched_references((number, checked_index_match(result, street)) for number, result in rows)


def reject_colliding_locations(results, project):
    locations = [(number, project(result["entrance"])) for number, result in results.items() if result["status"] == "matched"]
    for (first, a), (second, b) in combinations(locations, 2):
        if a.distance(b) <= 2:
            results[first] = results[second] = {"status": "ambiguous"}


def import_batch(manifest_path, database):
    manifest_path = manifest_path.resolve()
    manifest = read_manifest(manifest_path)
    street, source = manifest["street"], manifest["source"]
    postcode, road, project, coordinate, footprints = road_scope(street)
    frames = load_frames(manifest, road, project)
    if _reader() is None:
        raise ValueError("Local OCR models are unavailable.")
    by_number = defaultdict(list)
    for frame in frames:
        for reading in read_frame(manifest_path.parent, frame, street):
            by_number[reading["number"]].append(reading)
    results = {number: match_readings(readings, road, footprints, coordinate, source, street)
               for number, readings in by_number.items()}
    reject_colliding_locations(results, lambda p: Point(project(p["lng"], p["lat"])))
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database)) as db:
        db.executescript(SCHEMA)
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM facade_matches WHERE postcode = ? AND street = ?", (postcode, street))
            db.executemany("INSERT INTO facade_matches VALUES (?, ?, ?, ?)",
                           [(postcode, street, number, json.dumps({**result, "geometryVersion": MATCH_GEOMETRY_VERSION}))
                            for number, result in results.items()])
            db.execute("INSERT OR REPLACE INTO facade_batches VALUES (?, ?, ?)", (postcode, street, len(frames)))
    return {"frames": len(frames), "readNumbers": len(results),
            "matched": sum(result["status"] == "matched" for result in results.values())}


def lookup_batch(street, number, postcode, database=None):
    path = database if database is not None else index_path()
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'facade_batches'").fetchone():
            return None
        scope = (postcode, street)
        if street is not None:
            rows = db.execute("SELECT scanned FROM facade_batches WHERE postcode = ? AND street = ?", scope).fetchall()
            matches = db.execute("SELECT street, result FROM facade_matches WHERE postcode = ? AND street = ? AND number = ?",
                                 (*scope, number)).fetchall()
        else:
            rows = db.execute("SELECT scanned FROM facade_batches WHERE postcode = ?", (postcode,)).fetchall()
            matches = db.execute("SELECT street, result FROM facade_matches WHERE postcode = ? AND number = ?",
                                 (postcode, number)).fetchall()
    if not rows:
        return None
    counts = {"indexed": sum(row[0] for row in rows), "scanned": 0}
    if not matches:
        return {"status": "not_found", **counts}
    if len(matches) > 1:
        return {"status": "ambiguous", **counts}
    name, data = matches[0]
    return {**checked_index_match(data, name), **counts, "street": name}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--database", type=Path, default=index_path())
    args = parser.parse_args()
    try:
        print(json.dumps(import_batch(args.manifest, args.database)))
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as error:
        parser.exit(1, f"Facade import failed: {error}\n")
