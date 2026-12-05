"""Investigate unresolved satellite sections from the gates visible on a named street."""

import argparse
import fcntl
import json
import math
import os
from collections import Counter
from itertools import combinations
from pathlib import Path

from PIL import ImageDraw, ImageFont
from shapely import get_coordinates, transform
from shapely.geometry import LineString, Point, shape
from shapely.ops import nearest_points, unary_union

from facade_index import entrance_pair
from google_survey_capture import SIZE, StreetClient, SurveyPause, SurveyRoad, google_key, image_ray, make_pose, shifted
from house_number_vision import CROP_MODEL, VisionError, ask_vision, image_input, object_schema
from satellite_frontage import capture_versions, raster_for
from satellite_vision import POINT, PROMPT, SCHEMA, Crop, load_review, proposed_outlines, save_review, street_review_path
from street_survey import angular_gap, azimuth, road_position

EDGE = object_schema({"left": POINT, "right": POINT})
GATES = object_schema({"gates": {"type": "array", "maxItems": 8, "items": object_schema({
    "first": EDGE, "second": EDGE, "evidence": {"type": "string"},
})}, "note": {"type": "string"}})
VIEW_NAMES = ("first", "second")
WALLS_WITH_HOMES = object_schema({**SCHEMA["properties"], "homes": {
    "type": "array", "maxItems": 8, "items": object_schema({
        "gate": {"type": "integer", "minimum": 1, "maximum": 8}, "first": POINT, "second": POINT,
        "evidence": {"type": "string"},
    }),
}})
GATE_PROMPT = """
These images show the same stretch of street from two camera positions. Find main, independent property gates
that you can identify as the SAME physical opening in both views. The named street in front carries the camera.
Report a gate only when you see its direct driveway or pedestrian approach from this street. Skip gates facing
a side street, rear or service gates, open parking compounds, empty land, windows, and uncertain pairings. A
pedestrian leaf, an adjacent garage or a house door behind a property gate belongs to the same property when
they share the same access. Never transcribe addresses, licence plates, or personal information.

For each matched gate, mark two points at GROUND LEVEL at the left and right edges of the actual opening in
each image. Match the same two physical posts or corners between the views. Use [x,y] in thousandths of the
full image size from the upper left, with [1000,1000] at the lower right. The numbered rulers mark these
coordinates. Explain the visual match and direct access in evidence. Return an empty list when unsure.
"""
ROOF_PROMPT = """
The first two images are overhead. The last two images are two Street View perspectives with the matching
gates labeled G1, G2, etc. in yellow. Confirm there is an actual dwelling or independently occupied building
behind that opening, reached through that same gate. An iron gate, compound wall, patio, open shed, or parking
court does not establish a house, nor does a building to the side owned by the neighboring gate. Look through
and beyond each gate in both street views. When you see the same principal building behind it, add one homes
entry and mark a single matching fixed point at the ground-level base of that building's front facade measured
in each respective street image. Choose a clearly visible door threshold or lower front wall corner, not a
boundary wall, gate post or driveway. Leave homes empty when the site is open or the same point is unclear.

The yellow lines in the overhead view point into the properties and are not dividers. Report a roof only if a
confirmed home is linked to it by its gate and has clear eaves and side walls in the satellite pixels. Use at
most one complete home per gate. Keep ambiguous roof sides and adjoining homes out of the result. If there is
no supported home, return count 0 and no roof runs. All points use the 0–1000 system of the relevant image.
"""


def sample_positions(line, station, *, offsets=(-6, 6)):
    center = round(station / 6) * 6
    return [line.interpolate(max(0., min(line.length, center + offset))) for offset in offsets]


def street_views(client, route, target, camera_cache):
    center = target.representative_point()
    line, station, _ = road_position(route.road, center)
    curb = line.interpolate(station)
    toward_roof = LineString([curb, center])
    first_eave = nearest_points(toward_roof.intersection(target), curb)[0]
    # Point the camera just behind the front edge, including the gap between the eave and the street.
    aim = toward_roof.interpolate(min(toward_roof.length, toward_roof.project(first_eave) + 2))
    stops = {}

    def add_stop(stop):
        if not stop:
            return
        point = route.point(stop)
        distance = line.distance(point)
        if 5 < distance <= 8 and route.neighbors is not None and route.neighbors.distance(point) < distance:
            return
        if distance <= 8 and point.distance(aim) <= 27:
            stops[stop["pano"]] = stop

    def add_stops(positions):
        for point in positions:
            geo = route.coordinate(point)
            location = f"{geo['lat']:.7f},{geo['lng']:.7f}"
            if location not in camera_cache:
                camera_cache[location] = client.metadata(location, radius=9)
            add_stop(camera_cache[location])

    def pairs():
        eligible = []
        for a, b in combinations(stops.values(), 2):
            p, q = route.point(a), route.point(b)
            if (3 <= p.distance(q) <= 23 and 17 <= angular_gap(azimuth(p, aim), azimuth(q, aim)) <= 105
                    and (not a.get("date") or not b.get("date") or a["date"] == b["date"])):
                eligible.append((p.distance(aim) + q.distance(aim), a, b))
        return sorted(eligible, key=lambda pair: pair[0])

    add_stops(sample_positions(line, station))
    views = pairs()
    if not views:
        add_stops(sample_positions(line, station, offsets=(0, -12, 12)))
        for stop in camera_cache.values():
            add_stop(stop)
        views = pairs()
    if not views:
        return []
    poses = []
    for stop in views[0][1:]:
        origin = route.point(stop)
        heading = azimuth(origin, aim)
        radius = max(angular_gap(heading, azimuth(origin, Point(pair))) for pair in get_coordinates(target))
        poses.append(make_pose(stop, heading, -5, max(60, min(90, math.ceil(2 * radius + 12)))))
    return photograph(client, poses)


def photograph(client, poses):
    result = []
    for pose in poses:
        frame = client.image(pose)
        if frame is None:
            return []
        result.append((pose, frame[0], frame[1]))
    return result


def reframed_poses(record):
    if record.get("reframed") or record.get("reason") != "no_matching_gate":
        return None
    poses = record.get("views", [])
    if len(poses) != 2:
        return None
    for gate in record.get("gates", {}).get("gates", []):
        for index, name in enumerate(VIEW_NAMES):
            a, b = gate[name]["left"], gate[name]["right"]
            if min(a[0], b[0]) <= 22 or max(a[0], b[0]) >= 978:
                point = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2]
                pose = poses[index]
                yaw, _ = image_ray(pose, *(p * SIZE / 1000 for p in point))
                return [*poses[:index], make_pose(pose, yaw, pose["pitch"], pose["fov"]), *poses[index + 1:]]
    return None


def with_rulers(photo):
    marked = photo.copy()
    draw = ImageDraw.Draw(marked, "RGBA")
    font = ImageFont.load_default(size=12)
    for i in range(100, 1000, 100):
        at = round(i / 1000 * (SIZE - 1))
        draw.line([(at, 0), (at, SIZE - 1)], fill=(255, 255, 255, 45))
        draw.line([(0, at), (SIZE - 1, at)], fill=(255, 255, 255, 45))
        draw.text((at, 1), str(i), font=font, anchor="mt", fill="white", stroke_width=2, stroke_fill="black")
        draw.text((2, at), str(i), font=font, anchor="lm", fill="white", stroke_width=2, stroke_fill="black")
    return marked


def measured_post(route, views, points):
    readings = []
    for (pose, _, digest), point in zip(views, points, strict=True):
        if (not isinstance(point, list) or len(point) != 2
                or not all(type(n) is int and 0 < n < 1000 for n in point)):
            return None
        heading, elevation = image_ray(pose, *(value * SIZE / 1000 for value in point))
        readings.append({"point": route.point(pose), "heading": heading, "elevation": elevation,
                         "pano": pose["pano"], "digest": digest})
    result = entrance_pair(*readings, route.road, [], allow_uncertain_outline=True)
    if result is None:
        return None
    heights = [math.tan(math.radians(r["elevation"])) * result.distance(r["point"]) for r in readings]
    return result if all(-6 <= h <= 1 for h in heights) and abs(heights[0] - heights[1]) <= 2.5 else None


def direct_approach(route, left, right):
    width = left.distance(right)
    if not .85 <= width <= 10:
        return None
    gate = LineString([left, right]).interpolate(.5, normalized=True)
    road_edge = nearest_points(route.road, gate)[0]
    road_distance = gate.distance(road_edge)
    if not 2 <= road_distance <= 20:
        return None
    # For a street-facing opening, the route to the road crosses the gate roughly at a right angle.
    dot = (right.x - left.x) * (gate.x - road_edge.x) + (right.y - left.y) * (gate.y - road_edge.y)
    if abs(dot) / (width * road_distance) > .6:
        return None
    if route.neighbors is not None and route.neighbors.distance(gate) + 1.4 < road_distance:
        return None
    entry = LineString([road_edge, gate])
    if route.neighbors is not None and entry.difference(road_edge.buffer(1.4)).crosses(route.neighbors):
        return None
    return LineString([gate, shifted(gate, azimuth(road_edge, gate), 28)])


def assigned_target(path, targets, occupied):
    gate = Point(path.coords[0])
    hits = path.intersection(occupied)
    candidates = []
    for section, target in targets.items():
        overlap = path.intersection(target)
        if overlap.length < 5 or gate.distance(overlap) > 9:
            continue
        first = gate.distance(overlap)
        if not hits.is_empty and gate.distance(hits) < first - .5:
            continue
        candidates.append((first, section))
    candidates.sort()
    if candidates and (len(candidates) == 1 or candidates[1][0] - candidates[0][0] > 3):
        return candidates[0][1]
    return None


def match_outlines(outlines, approaches, project, homes=None):
    candidates = []
    for outline in outlines:
        polygon = transform(shape(outline), project, interleaved=False)
        matches = [index for index, line in enumerate(approaches) if line.intersection(polygon).length >= 5]
        if len(matches) == 1 and (homes is None or matches[0] in homes and polygon.distance(homes[matches[0]]) <= 2):
            candidates.append((matches[0], outline))
    counts = Counter(index for index, _ in candidates)
    return [outline for index, outline in candidates if counts[index] == 1]


def find_gates(key, views, requests):
    content = [{"type": "input_text", "text": GATE_PROMPT},
               *(image_input(with_rulers(photo), 1100, minimum=920, model=CROP_MODEL, lossless=True) for _, photo, _ in views)]
    requests["vision"] += 1
    return ask_vision(key, CROP_MODEL, "street_view_frontage_gates", GATES, content, 2000, timeout=50)


def observed_approaches(route, views, scene, section, targets, occupied):
    matched = []
    for gate in scene["gates"]:
        if not gate["evidence"].strip():
            continue
        left, right = [measured_post(route, views, [gate[k][side] for k in VIEW_NAMES]) for side in ("left", "right")]
        if left is None or right is None or (approach := direct_approach(route, left, right)) is None:
            continue
        if assigned_target(approach, targets, occupied) != section:
            continue
        if all(Point(approach.coords[0]).distance(Point(other.coords[0])) > 2 for other, _ in matched):
            matched.append((approach, gate))
    return matched


def with_gate_labels(photo, matched, view_name):
    marked = with_rulers(photo)
    draw = ImageDraw.Draw(marked)
    font = ImageFont.load_default(size=24)
    for index, (_, gate) in enumerate(matched, 1):
        edge = gate[view_name]
        left, right = [tuple(value * (SIZE - 1) / 1000 for value in edge[side]) for side in ("left", "right")]
        draw.line([left, right], fill="#ffe650", width=4)
        draw.text(((left[0] + right[0]) / 2, (left[1] + right[1]) / 2), f"G{index}",
                  font=font, fill="#ffe650", stroke_width=2, stroke_fill="black", anchor="mt")
    return marked


def confirmed_homes(route, views, candidates, approaches, target):
    homes = {}
    duplicates = {gate for gate, count in Counter(h["gate"] for h in candidates).items() if count > 1}
    for home in candidates:
        gate = home["gate"] - 1
        if not 0 <= gate < len(approaches) or home["gate"] in duplicates or not home["evidence"].strip():
            continue
        point = measured_post(route, views, [home[name] for name in VIEW_NAMES])
        if (point is not None and target.buffer(2).covers(point) and approaches[gate].distance(point) <= 4):
            homes[gate] = point
    return homes


def investigate(route, client, identity, target, targets, occupied, camera_cache, raster, key, requests, previous=None):
    record = {"section": identity, "pairedViews": False, "reading": {"count": 0}, "outlines": [], "frontAimTried": True}
    retry = reframed_poses(previous) if previous else None
    if retry:
        views = photograph(client, retry)
    elif previous and previous.get("views"):
        views = photograph(client, previous["views"])
    else:
        views = street_views(client, route, target, camera_cache)
    if not views:
        return {**record, "reason": "no_independent_views"}
    scene = previous["gates"] if previous and previous.get("gates") and not retry else find_gates(key, views, requests)
    matched = observed_approaches(route, views, scene, identity, targets, occupied)
    record.update(pairedViews=True, views=[pose for pose, _, _ in views], gates=scene, reframed=bool(retry))
    if not matched and not record["reframed"] and (retry := reframed_poses({**record, "reason": "no_matching_gate"})):
        if revised := photograph(client, retry):
            views = revised
            scene = find_gates(key, views, requests)
            matched = observed_approaches(route, views, scene, identity, targets, occupied)
            record.update(views=[pose for pose, _, _ in views], gates=scene, reframed=True)
    approaches = [line for line, _ in matched]
    record["matchedGates"] = [route.coordinate(Point(line.coords[0])) for line in approaches]
    if not approaches:
        return {**record, "reason": "no_matching_gate"}
    crop = Crop.along_road(target, route.road)
    content = [{"type": "input_text", "text": PROMPT + ROOF_PROMPT},
               *(image_input(photo, 1200, model=CROP_MODEL, lossless=True)
                 for photo in crop.images(raster, route.coordinate, approaches=approaches)),
               *(image_input(with_gate_labels(view[1], matched, name), 1100, minimum=920, model=CROP_MODEL, lossless=True)
                 for view, name in zip(views, VIEW_NAMES, strict=True))]
    requests["vision"] += 1
    reading = ask_vision(key, CROP_MODEL, "street_confirmed_satellite_walls", WALLS_WITH_HOMES, content, 2500, timeout=65)
    homes = confirmed_homes(route, views, reading["homes"], approaches, target)
    outlines = match_outlines(proposed_outlines(crop, reading, route.coordinate), approaches, route.project, homes)
    reason = "roof_found" if outlines else "roof_unclear" if homes else "no_building_behind_gate"
    return {**record, "reading": reading, "outlines": outlines, "frontWallCheck": True, "confirmedHomes": len(homes), "reason": reason}


def main():
    from map_range import map_range

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("address", help="Survey street and five-digit postcode")
    parser.add_argument("--camera-cache", type=Path, help="Optional metadata checkpoint for this survey")
    args = parser.parse_args()
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key or not google_key():
        parser.error("The existing Google Street View and OpenAI credentials are required.")
    versions = capture_versions()
    result = map_range({"address": args.address, "frontage": "satellite"}, include_vision=False)
    if result.get("kind") != "street":
        parser.error("Use a single surveyed street with its postcode.")
    route = SurveyRoad(result["street"])
    raster = raster_for(shape(result["boundary"]), versions)
    if raster is None or capture_versions() != versions:
        parser.error("Satellite imagery is unavailable or changed during setup.")
    features = result["geometry"]["features"]
    pending = [item for item in features if item["properties"]["kind"] == "unresolved"]
    targets = {item["properties"]["id"]: transform(shape(item["geometry"]), route.project, interleaved=False)
               for item in pending}
    occupied = unary_union([transform(shape(item["geometry"]), route.project, interleaved=False)
                            for item in features if item["properties"]["kind"] == "house"])
    camera_cache = json.loads(args.camera_cache.read_text()) if args.camera_cache and args.camera_cache.exists() else {}
    requests = Counter()

    def reserve(kind):
        requests[kind] += 1

    client = StreetClient(reserve)
    failures = 0
    for item in pending:
        identity = item["properties"]["id"]
        path = street_review_path(versions, item)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            record = load_review(path)
            if (record is None or reframed_poses(record)
                    or (record["reason"] == "no_independent_views" and not record.get("frontAimTried"))
                    or (record["outlines"] and not record.get("frontWallCheck"))):
                try:
                    record = investigate(route, client, identity, targets[identity], targets, occupied,
                                         camera_cache, raster, key, requests, previous=record)
                    save_review(path, record)
                except (SurveyPause, VisionError) as error:
                    failures += 1
                    print(json.dumps({"section": identity, "error": str(error), "requests": dict(requests)}), flush=True)
                    if isinstance(error, SurveyPause):
                        break
                    continue
                finally:
                    if args.camera_cache:
                        save_review(args.camera_cache, camera_cache)
            print(json.dumps({"section": identity, "reason": record["reason"], "paired": record["pairedViews"],
                              "visible": len(record.get("gates", {}).get("gates", [])),
                              "matched": len(record.get("matchedGates", [])), "added": len(record["outlines"]),
                              "confirmedHomes": record.get("confirmedHomes", 0), "reframed": record.get("reframed", False),
                              "requests": dict(requests)}, ensure_ascii=False), flush=True)
    return int(failures > 0)


if __name__ == "__main__":
    raise SystemExit(main())
