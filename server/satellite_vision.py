"""Review unresolved satellite frontages with image evidence and map the visible walls back to the survey."""

import argparse
import fcntl
import hashlib
import json
import math
import os
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from shapely import get_parts, transform
from shapely.errors import GEOSException
from shapely.geometry import MultiLineString, MultiPolygon, Point, Polygon, mapping, shape
from shapely.ops import linemerge, unary_union

from facade_index import project_road
from house_number_vision import CROP_MODEL, VisionError, ask_vision, image_input, object_schema
from roof_divisions import CELL_WIDTH
from satellite_frontage import CAPTURES, capture_versions, raster_for
from street_survey import road_position

REVIEWS = CAPTURES / "frontage-vision"
REVISION = 1
METER = 1 / 111_320
POINT = {"type": "array", "minItems": 2, "maxItems": 2,
         "items": {"type": "integer", "minimum": 0, "maximum": 1000}}
WALL = object_schema({"front": POINT, "back": POINT,
                      "bend": {"anyOf": [POINT, {"type": "null"}]}, "evidence": {"type": "string"}})
SCHEMA = object_schema({"count": {"type": "integer", "minimum": 0, "maximum": 30},
                        "runs": {"type": "array", "maxItems": 8, "items": object_schema({
                            "walls": {"type": "array", "minItems": 2, "maxItems": 31, "items": WALL},
                        })}, "note": {"type": "string"}})
PROMPT = """
Identify individual street-facing houses by their visible built outlines in these two versions of the same
satellite crop. The first is the unmarked image. The second has a cyan search perimeter and a coordinate grid.
The named street is on the lower side of the target. Use surrounding roofs as context. Only report complete
units in the cyan perimeter, allowing a small alignment error at its edge. The cyan line is only a search
perimeter, not evidence of a wall. Exclude car parks, trees, road, yards, sheds and roof extensions of houses
already mostly outside the perimeter. The front point is the corner at the visible street-facing building eave,
not the street or the entrance gate. The back point is the corner at the rear building eave. A wall should run
between them, with an optional bend when the wall has a visible change of direction.

For each contiguous run of clearly visible homes, list its left exterior wall, shared walls, and right exterior
wall once each from left to right. Count the units between these walls. Give an image-based observation for
each wall, such as the material change continuing from the front to the rear or a continuous narrow roof gap.
Roof ridge lines that go through the middle of a single home and lines on driveways are not party walls. Do not
split based on equal widths, an expected house count, or a change in roof color alone. Return only the portions
you can delineate, leaving unclear portions out. If no complete unit has visible boundaries, return count 0 and
no runs. In the note, explain what is visible and what remains unclear.

Each point is [x, y] in thousandths of the image width and height. The top-left is [0, 0] and the bottom-right
is [1000, 1000]. Use the grid to place points on the actual visible eaves and side walls. Coordinates supplied
in the image are location aids only. Do not guess covered or missing geometry.
"""
WALL_RECHECK = """
An earlier attempt returned a bend point beyond an eave. Review the unmarked image again and trace the visible
side edges of the same building, using the grid only to measure positions. Check that the two walls bound the
same roof from its front to its rear. When the actual side edge is straight, set bend to null. Adjacent porches,
including lighter surfaces that extend toward another building, should only be included if visibly part of the
same unit. Trace the eave-to-eave edge on the image rather than tracing the cyan line. If either side or either
eave cannot be located, leave that unit out.
"""


@dataclass
class Crop:
    origin: tuple[float, float]
    axis: tuple[float, float]
    target: Polygon | MultiPolygon
    bounds: tuple[float, float, float, float]

    @classmethod
    def along_road(cls, target, road):
        line, station, side = road_position(road, target.representative_point())
        start = line.interpolate(max(0., station - 5.))
        end = line.interpolate(min(line.length, station + 5.))
        dx, dy = end.x - start.x, end.y - start.y
        length = math.hypot(dx, dy)
        if not length or not side:
            raise ValueError("Cannot orient the crop to the frontage road.")
        anchor = line.interpolate(station)
        ax, ay = dx * side / length, dy * side / length
        local = transform(target, lambda x, y: ((x - anchor.x) * ax + (y - anchor.y) * ay,
                                                (y - anchor.y) * ax - (x - anchor.x) * ay), interleaved=False)
        left, bottom, right, top = local.bounds
        # Keep the road and a little of the surrounding row visible in the crop.
        return cls((anchor.x, anchor.y), (ax, ay), local, (left - 8., min(-4., bottom - 7.), right + 8., top + 8.))

    def ground(self, x, y):
        ax, ay = self.axis
        return self.origin[0] + x * ax - y * ay, self.origin[1] + x * ay + y * ax

    def from_image(self, point):
        if (not isinstance(point, list) or len(point) != 2
                or not all(type(n) is int and 0 <= n <= 1000 for n in point)):
            raise ValueError("Wall point is outside the crop.")
        left, bottom, right, top = self.bounds
        return left + (right - left) * point[0] / 1000, top - (top - bottom) * point[1] / 1000

    def images(self, raster, coordinate, *, approaches=()):
        left, bottom, right, top = self.bounds
        scale = max(min(r.resolution for r in raster.rasters), max(right - left, top - bottom) / 1200)
        xs = np.linspace(left, right, max(2, math.ceil((right - left) / scale) + 1))
        ys = np.linspace(top, bottom, max(2, math.ceil((top - bottom) / scale) + 1))
        x, y = self.ground(xs[None, :], ys[:, None])
        pixels = raster.sample(x, y, coordinate)
        pixels[pixels[:, :, 3] < 250, :3] = (57, 62, 66)
        original = Image.fromarray(pixels[:, :, :3])
        ratio = 1200 / max(original.size)
        original = original.resize(tuple(round(v * ratio) for v in original.size), Image.Resampling.LANCZOS)
        marked = original.copy()
        width, height = original.width - 1, original.height - 1
        draw = ImageDraw.Draw(marked, "RGBA")
        font = ImageFont.load_default(size=18)

        def pixel(x, y):
            return (x - left) / (right - left) * width, (top - y) / (top - bottom) * height

        for step in range(100, 1000, 100):
            x, y = round(step / 1000 * width), round(step / 1000 * height)
            draw.line([(x, 0), (x, height)], fill=(255, 255, 255, 65))
            draw.line([(0, y), (width, y)], fill=(255, 255, 255, 65))
            draw.text((x, 2), str(step), font=font, anchor="mt", fill="white", stroke_width=2, stroke_fill="black")
            draw.text((3, y), str(step), font=font, anchor="lm", fill="white", stroke_width=2, stroke_fill="black")
        for part in get_parts(self.target):
            for ring in (part.exterior, *part.interiors):
                draw.line([pixel(x, y) for x, y in ring.coords], fill=(0, 238, 244, 225), width=3)
        ax, ay = self.axis
        for index, approach in enumerate(approaches, 1):
            path = []
            for x, y in approach.coords:
                dx, dy = x - self.origin[0], y - self.origin[1]
                path.append(pixel(dx * ax + dy * ay, dy * ax - dx * ay))
            draw.line(path, fill=(255, 230, 80, 195), width=3)
            draw.text(path[0], f"G{index}", font=font, anchor="mb", fill="#ffe650", stroke_width=2, stroke_fill="black")
        return original, marked


def review_path(versions, section):
    digest = hashlib.sha256(repr((REVISION, versions)).encode()).hexdigest()
    fingerprint = hashlib.sha256(json.dumps(section, sort_keys=True).encode()).hexdigest()
    return REVIEWS / digest / f"{fingerprint}.json"


def street_review_path(versions, section):
    return review_path(versions, section).with_suffix(".street.json")


def load_review(path):
    try:
        record = json.loads(path.read_text())
        if (isinstance(record, dict) and isinstance(record.get("outlines"), list)
                and isinstance(record.get("reading"), dict) and "count" in record["reading"]):
            return record
    except (OSError, ValueError):
        pass
    return None


def proposed_outlines(crop, reading, coordinate):
    """Build one shared boundary per wall and keep only complete, nonoverlapping units."""
    try:
        outlines = []
        for run in reading["runs"]:
            walls = []
            for entry in run["walls"]:
                front, back = (crop.from_image(entry[key]) for key in ("front", "back"))
                if not entry["evidence"].strip() or not 7.5 <= back[1] - front[1] <= 33:
                    return []
                bend = crop.from_image(entry["bend"]) if entry["bend"] is not None else None
                if bend and not front[1] < bend[1] < back[1]:
                    return []
                walls.append([front, *([bend] if bend else []), back])
            for left, right in pairwise(walls):
                if any(not .9 * CELL_WIDTH[0] <= r[0] - l[0] <= 1.35 * CELL_WIDTH[1]
                       for l, r in ((left[0], right[0]), (left[-1], right[-1]))):
                    return []
                proposed = Polygon([*left, *reversed(right)])
                if not proposed.is_valid or not 30 <= proposed.area <= 285:
                    return []
                clipped = proposed.intersection(crop.target)
                if (clipped.geom_type != "Polygon" or clipped.area < max(30, .85 * proposed.area)
                        or any(part.intersection(clipped).area > .01 for part in outlines)):
                    return []
                outlines.append(clipped)
        if type(reading["count"]) is not int or reading["count"] != len(outlines):
            return []
    except (AttributeError, KeyError, TypeError, ValueError, GEOSException):
        return []

    def lonlat(x, y):
        origin, u = coordinate(Point(0, 0)), coordinate(Point(1, 1))
        east, north = crop.ground(x, y)
        return origin["lng"] + east * (u["lng"] - origin["lng"]), origin["lat"] + north * (u["lat"] - origin["lat"])

    return [mapping(transform(part, lonlat, interleaved=False)) for part in outlines]


def retryable_bends(crop, reading, coordinate):
    """Ask for a reread only if inconsistent bends are the sole geometry problem."""
    straight = deepcopy(reading)
    changed = False
    try:
        for run in straight["runs"]:
            for wall in run["walls"]:
                if wall["bend"] is not None and not wall["back"][1] < wall["bend"][1] < wall["front"][1]:
                    wall["bend"] = None
                    changed = True
    except (IndexError, KeyError, TypeError):
        return False
    return changed and bool(proposed_outlines(crop, straight, coordinate))


def apply_reviews(features, versions):
    updated = []
    reviewed = 0
    street_reviewed = street_viewed = 0
    for item in features:
        props = item["properties"]
        record, street = None, None
        if props["kind"] == "unresolved":
            record = load_review(review_path(versions, item))
            reviewed += record is not None
            street = load_review(street_review_path(versions, item))
            if street is not None:
                street_reviewed += 1
                street_viewed += street.get("pairedViews") is True
                record = street
        new = []
        if (record and record["outlines"]
                and (street is None or street.get("pairedViews") is True and street.get("frontWallCheck") is True
                     and type(street.get("confirmedHomes")) is int and street["confirmedHomes"] >= len(record["outlines"]))):
            try:
                target = shape(item["geometry"])
                cells = [shape(outline) for outline in record["outlines"]]
                if not all(cell.geom_type == "Polygon" and cell.is_valid and cell.area > 0 for cell in cells):
                    updated.append(item)
                    continue
                area = unary_union(cells)
                if (target.buffer(.02 * METER).covers(area)
                        and sum(c.area for c in cells) - area.area <= .02 * METER ** 2):
                    remaining = [part for part in get_parts(target.difference(area))
                                 if part.geom_type == "Polygon" and part.area >= 28 * METER ** 2
                                 and not part.buffer(-1.4 * METER).is_empty]
                    evidence = {"streetRefined": True, "frontageChecked": True} if street else {"visionRefined": True}
                    label = "Google Street View entrance verification" if street else "OpenAI assisted outline mapping"
                    for index, cell in enumerate(cells, 1):
                        new.append({"type": "Feature", "geometry": mapping(cell),
                                    "properties": {**props, "kind": "house", "id": f"{props['id']}/vision-{index}",
                                                   "estimated": True, "needsReview": True, "label": label, **evidence}})
                    if remaining:
                        new.append({**item, "geometry": mapping(unary_union(remaining))})
            except (AttributeError, KeyError, TypeError, ValueError, GEOSException):
                new = []
        updated.extend(new or [item])
    summary = {}
    if reviewed:
        summary.update(visionReviewed=reviewed, visionRefined=sum(f["properties"].get("visionRefined", False) for f in updated))
    if street_reviewed:
        summary.update(streetReviewed=street_reviewed, streetViewed=street_viewed,
                       streetRefined=sum(f["properties"].get("streetRefined", False) for f in updated))
    return updated, summary


def save_review(path, record):
    with NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as output:
        temp = Path(output.name)
        try:
            json.dump(record, output)
            output.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def review_section(item, versions, road, project, coordinate, raster, key):
    path = review_path(versions, item)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        saved = load_review(path)
        if saved and (saved["outlines"] or "wallCheck" in saved or not saved["reading"]["count"]):
            return saved, 0
        target = transform(shape(item["geometry"]), project, interleaved=False)
        crop = Crop.along_road(target, road)
        content = None
        calls = 0

        def read(extra=""):
            nonlocal content, calls
            if content is None:
                content = [image_input(photo, 1200, model=CROP_MODEL, lossless=True)
                           for photo in crop.images(raster, coordinate)]
            calls += 1
            return ask_vision(key, CROP_MODEL, "satellite_frontage_walls", SCHEMA,
                              [{"type": "input_text", "text": PROMPT + extra}, *content], 2100, timeout=55)

        try:
            if saved is None:
                reading = read()
                saved = {"section": item["properties"]["id"], "model": CROP_MODEL, "reading": reading,
                         "outlines": proposed_outlines(crop, reading, coordinate)}
                save_review(path, saved)
            if not saved["outlines"] and retryable_bends(crop, saved["reading"], coordinate):
                reading = read(WALL_RECHECK)
                saved.update(wallCheck=reading, outlines=proposed_outlines(crop, reading, coordinate))
                save_review(path, saved)
        except VisionError as error:
            return {"section": item["properties"]["id"], "error": str(error)}, calls
        return saved, calls


def main():
    from map_range import inventory, map_range

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("address", help="Survey street name and five-digit postcode")
    args = parser.parse_args()
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        parser.error("Set OPENAI_API_KEY in the existing project environment.")
    versions = capture_versions()
    result = map_range({"address": args.address, "frontage": "satellite"}, include_vision=False)
    if result.get("kind") != "street":
        parser.error("Use an address for one surveyed street with its postcode.")
    sections = [f for f in result["geometry"]["features"] if f["properties"]["kind"] == "unresolved"]
    if not sections:
        print("No unresolved sections in this street.")
        return 0
    merged = linemerge([shape(seg["geometry"]) for seg in inventory()[0][result["street"]]])
    road, project, coordinate, _ = project_road(MultiLineString([merged]) if merged.geom_type == "LineString" else merged, [])
    raster = raster_for(shape(result["boundary"]), versions)
    if raster is None or capture_versions() != versions:
        parser.error("Satellite imagery changed. Rerun with the completed capture.")

    def review(item):
        try:
            return review_section(item, versions, road, project, coordinate, raster, key)
        except ValueError as error:
            return {"section": item["properties"]["id"], "error": str(error)}, 0

    print(f"{result['street']}: {len(sections)} unresolved sections", flush=True)
    failed = False
    with ThreadPoolExecutor(max_workers=3) as pool:
        for saved, requests in pool.map(review, sections):
            # Errors stay retryable. Keep results that passed even if a different image failed.
            failed |= "error" in saved
            reading = saved.get("wallCheck", saved.get("reading", {}))
            print(json.dumps({"section": saved["section"], "requests": requests,
                              "read": reading.get("count"), "accepted": len(saved.get("outlines", ())),
                              "note": reading.get("note"), "error": saved.get("error")},
                             ensure_ascii=False), flush=True)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
