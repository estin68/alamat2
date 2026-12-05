"""Pilot street inventory, survey geometry, entrance matching and archived evidence."""
import json
import math
import sqlite3
from collections import defaultdict
from contextlib import closing
from functools import lru_cache
from itertools import combinations

import cv2
from shapely.geometry import LineString, MultiLineString, Point, Polygon, mapping, shape
from shapely.ops import substring

from address_resolver import registry_path
from entrance_review import STREET_INVENTORY
from facade_index import entrance_pair, match_readings, outline_uncertain, plate_literal, project_road
from map_address_registry import saved_map_entrance
from household_numbers import bracket_numbers
from street_entrance import match_street_plate
from street_view_geometry import angular_gap, azimuth

PILOT_STREET = "Jalan Desa Temiang 1"
POSTCODE = "70200"
CELL_METERS = 18
PILOT_LENGTH_METERS = 44


@lru_cache(maxsize=1)
def inventory():
    features = json.loads(STREET_INVENTORY.read_text())["features"]
    boundary = STREET_INVENTORY.parents[1].parent / "public/areas/taman-desa-temiang-70200.geojson"
    places = json.loads(STREET_INVENTORY.with_name("temiang-landmarks.json").read_text())["places"]
    roads = defaultdict(list)
    outlines = defaultdict(list)
    for feature in features:
        props = feature["properties"]
        if props["kind"] == "road":
            roads[props["name"] or feature["id"]].append(feature)
        elif props["kind"] == "building_outline":
            outlines[props.get("street_candidate") or props.get("road_candidate_id")].append(feature)
    boundary = shape(json.loads(boundary.read_text())["geometry"])
    return roads, outlines, places, boundary, features


def label(street):
    return "未命名路段 " + street.removeprefix("osm:") if street.startswith("osm:") else street


def pilot_segment(paths):
    road, _, _, _ = project_road(MultiLineString(paths), [])
    index, line = max(enumerate(road.geoms), key=lambda item: item[1].length)
    start = round(line.length * .60 - PILOT_LENGTH_METERS / 2, 3)
    return {"index": index, "startMeters": start, "endMeters": start + PILOT_LENGTH_METERS}


def catalog():
    roads, outlines, places, boundary, features = inventory()
    streets = [{"id": street, "name": label(street), "outlines": len(outlines[street]),
                "bounds": list(MultiLineString([shape(item["geometry"]) for item in segments]).bounds),
                "lengthMeters": round(sum(item["properties"]["length_m"] for item in segments))}
               for street, segments in sorted(roads.items(), key=lambda item: (item[0] != PILOT_STREET, item[0].startswith("osm:"), item[0]))]
    return {"streets": streets, "postcode": POSTCODE, "outlineCount": sum(
        item["properties"]["kind"] == "building_outline" for item in features), "boundary": mapping(boundary),
        "landmarkCount": len(places), "pilotSegment": pilot_segment([shape(item["geometry"]) for item in roads[PILOT_STREET]])}


def identify(payload):
    street = payload.get("street")
    strategy = payload.get("strategy", "landmark")
    cold = payload.get("cold", False)
    if not isinstance(street, str) or street not in inventory()[0] or strategy not in ("landmark", "junction") or type(cold) is not bool:
        raise ValueError("请选择红线内的街道与调查方式。")
    if strategy == "junction" and not cold:
        raise ValueError("路口对照使用独立测试记录。")
    segment = payload.get("segment")
    if segment is None:
        return street, strategy, cold, json.dumps([1, street, strategy, cold])
    if not isinstance(segment, dict) or set(segment) != {"index", "startMeters", "endMeters"}:
        raise ValueError("请选择街道上的有效路段。")
    index, start, end = (segment[key] for key in ("index", "startMeters", "endMeters"))
    paths = [shape(item["geometry"]) for item in inventory()[0][street]]
    road, _, _, _ = project_road(MultiLineString(paths), [])
    if (type(index) is not int or not 0 <= index < len(road.geoms)
            or any(type(value) not in (float, int) for value in (start, end))
            or not 0 <= start < end <= road.geoms[index].length or end - start < 5):
        raise ValueError("请选择街道上至少 5 米的有效路段。")
    return street, strategy, cold, json.dumps([1, street, strategy, cold, [index, float(start), float(end)]])


def archived_report(db, run):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='street_survey_progress'").fetchone():
        return None
    row = db.execute("SELECT data FROM street_survey_progress WHERE run=?", (run,)).fetchone()
    return json.loads(row[0]) if row else None


def saved_progress(payload):
    *_, run = identify(payload)
    path = registry_path()
    if not path.is_file():
        return {"report": None}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return {"report": archived_report(db, run)}


def saved_photo(payload):
    street, _, _, run = identify(payload)
    number = payload.get("number")
    if not isinstance(number, str):
        raise ValueError("请选择要查看的门牌。")
    path = registry_path()
    if not path.is_file():
        return {"door": None}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        report = archived_report(db, run) or {}
        row = next((item for item in report.get("doors", []) if item["number"] == number), None)
        if not row:
            return {"door": None}
        if row["status"] == "reused":
            result = saved_map_entrance({"addressId": row["addressId"]}, path)
            return {"door": {**row, **{key: result[key] for key in ("facade", "viewpoint", "approachStreet") if result.get(key)}}}
        selected = row.get("photoIds", [])
        frames = [photo_id.rsplit(":", 1)[0] for photo_id in selected] if selected else report.get("frames", [])
        photos = []
        if frames and db.execute("SELECT 1 FROM sqlite_master WHERE name='street_survey_frames'").fetchone():
            records = db.execute("SELECT data FROM street_survey_frames WHERE run=? AND frame IN (SELECT value FROM json_each(?))",
                                 (run, json.dumps(frames)))
            photos = [item for (data,) in records for item in json.loads(data)["plates"] if item["number"] == number]
    literal = row.get("literal")
    if selected:
        by_id = {item["photoId"]: item for item in photos}
        photos = [by_id[photo_id] for photo_id in selected if photo_id in by_id]
    elif literal:
        photos = [item for item in photos if item["literal"] == literal]
    fields = ("image", "detail", "box", "capturedAt", "literal", "source", "credit")
    facade = {"photos": [{key: item[key] for key in fields if key in item} for item in photos[:2]], "literal": literal} if photos else None
    if facade and photos[0].get("appearance"):
        facade["appearance"] = photos[0]["appearance"]
    return {"door": {**row, "facade": facade, "approachStreet": street}}


def projected(point, project):
    return Point(project(point["lng"], point["lat"])) if isinstance(point, dict) else Point(project(*point))


def road_position(road, position):
    line = min(road.geoms, key=lambda line: line.distance(position))
    station = line.project(position)
    foot = line.interpolate(station)
    a, b = line.interpolate(max(0, station - 1)), line.interpolate(min(line.length, station + 1))
    cross = (b.x - a.x) * (position.y - foot.y) - (b.y - a.y) * (position.x - foot.x)
    return line, station, 1 if cross > 0 else -1 if cross < 0 else 0


def in_segment(road, position, segment):
    if segment is None:
        return True
    line, station, _ = road_position(road, position)
    return line.equals(road.geoms[segment[0]]) and segment[1] <= station <= segment[2]


def route_cells(road, junctions, coordinate, segment=None):
    cells = []
    offset = 0
    for index, line in enumerate(road.geoms):
        if segment is not None and index != segment[0]:
            offset += line.length
            continue
        lower, upper = segment[1:] if segment is not None else (0, line.length)
        crossings = (line.project(point) for point in junctions if line.distance(point) < .1)
        cuts = sorted({lower, upper, *(position for position in crossings if lower < position < upper)})
        for section, (start, end) in enumerate(zip(cuts, cuts[1:])):
            count = max(1, math.ceil((end - start) / CELL_METERS))
            for cell in range(count):
                a, b = start + (end - start) * cell / count, start + (end - start) * (cell + 1) / count
                if b - a < .05:
                    continue
                span = substring(line, a, b)
                geo = [list(coordinate(Point(point)).values()) for point in span.coords]
                cells.append({"id": str(len(cells) + 1), "segment": index, "section": section, "lengthMeters": round(b - a),
                              "start": a + offset, "end": b + offset, "coordinates": geo, "center": line.interpolate((a + b) / 2)})
        offset += line.length
    return cells


def camera_cells(frame, cells, road):
    if frame["kind"] == "unlocated":
        return []
    point = frame["point"]
    bearings = [frame["road_heading"] - 90, frame["road_heading"] + 90] if frame["kind"] == "equirectangular" else [frame["heading"]]
    half_fov = 29 if frame["kind"] == "equirectangular" else frame["fov"] / 2
    cones = []
    for heading in bearings:
        angles = [math.radians(heading - half_fov + half_fov * i / 6) for i in range(13)]
        cones.append(Polygon([(point.x, point.y), *((point.x + 21 * math.sin(angle), point.y + 21 * math.cos(angle))
                                                     for angle in angles)]))
    covered = []
    for cell in cells:
        line = road.geoms[cell["segment"]]
        middle = line.project(cell["center"])
        half = (cell["end"] - cell["start"]) / 2
        low, high = max(0, middle - half), min(line.length, middle + half)
        span = substring(line, low, high)
        for side in (1, -1):
            frontage = span.offset_curve(side * 8)
            if any(cone.intersects(frontage) for cone in cones):
                covered.append((cell["id"], side))
    return covered


def compare_marks(facade):
    def frame(photo):
        x, y, w, h = photo["box"]
        return {"image": photo["image"].removeprefix("data:image/jpeg;base64,"),
                "box": [x, y, min(1, x + w), min(1, y + h)]}
    try:
        return match_street_plate({"frames": [frame(photo) for photo in facade["photos"]]})["status"] == "matched"
    except (ValueError, cv2.error):
        return False


def survey_conflict(row):
    # Earlier checkpoints stored a conflicting pair as a read, sometimes merged with an existing pin.
    return row["status"] == "conflict" or row.get("reason") == "conflict" or row.get("surveyReason") == "conflict"


def estimate_missing(doors, gates, road, project, coordinate, cells):
    def station(door):
        return road.project(projected(door["point"], project))

    placed = [item for item in doors if item["status"] in ("reused", "verified") and item.get("point")]
    read_numbers = {item["number"] for item in doors}
    for side in (1, -1):
        known = sorted((item for item in placed if item["side"] == side), key=station)
        for first, second in zip(known, known[1:]):
            lower, upper = station(first), station(second)
            sections = {(cell["segment"], cell["section"]) for cell in cells if cell["end"] > lower and cell["start"] < upper}
            if len(sections) != 1:
                continue
            def blocks(item):
                point = item.get("point") or item.get("displayPoint")
                if item["status"] not in ("conflict", "paired", "read") or not point:
                    return False
                local = projected(point, project)
                return road_position(road, local)[2] == side and lower < road.project(local) < upper
            if any(blocks(item) for item in doors):
                continue
            candidates = [gate for gate in gates if lower + 2 < road.project(gate) < upper - 2
                          and road_position(road, gate)[2] == side]
            candidates.sort(key=road.project)
            numbers = bracket_numbers(first["number"], second["number"], len(candidates))
            stations = [lower, *(road.project(g) for g in candidates), upper]
            if not numbers or read_numbers.intersection(numbers) or any(not 2 < b-a <= 16 for a,b in zip(stations, stations[1:])):
                continue
            for gate, number in zip(candidates, numbers, strict=True):
                doors.append({"number": number, "point": coordinate(gate), "side": side, "between": len(candidates),
                              "status": "inferred", "neighbors": [first["number"], second["number"]]})
                read_numbers.add(number)


def common_threshold(first, second, marker, road, footprints):
    """Intersect the same visible jamb across cameras even when their other jamb is occluded."""
    from google_survey_capture import image_ray, shifted

    ga, gb = first["gateRef"], second["gateRef"]
    headings = {name: (ga["feet"][name], gb["feet"][name]) for name in ga["feet"].keys() & gb["feet"].keys()}
    if ga["nearMeasured"] and gb["nearMeasured"] and ga.get("nearSide") == gb.get("nearSide"):
        headings["nearest"] = first["gateHeading"], second["gateHeading"]
    measured = {}
    for name, (a, b) in headings.items():
        point = entrance_pair({**first, "heading": a}, {**second, "heading": b}, road, footprints,
                              allow_uncertain_outline=True)
        if point is not None:
            measured[name] = point
    # One post may be hidden by a planter. The other, stereo-measured post gives a
    # metric ground plane in the view that can see both feet of this same opening.
    for known, missing in (("left", "right"), ("right", "left")):
        if known not in measured or missing in measured:
            continue
        proposals = []
        for obs, gate in ((first, ga), (second, gb)):
            pixels = gate.get("footPixels", {})
            if known not in pixels or missing not in pixels:
                continue
            _, down = image_ray(gate["pose"], *pixels[known])
            yaw, down_other = image_ray(gate["pose"], *pixels[missing])
            if not (-60 < down < -5 and -60 < down_other < -5):
                continue
            origin = obs["point"]
            height = origin.distance(measured[known]) * math.tan(math.radians(-down))
            if 1.3 <= height <= 3.8:
                point = shifted(origin, yaw, height / math.tan(math.radians(-down_other)))
                if (1 <= point.distance(measured[known]) <= 15 and
                        road_position(road, point)[2] == road_position(road, marker)[2]):
                    proposals.append(point)
        if proposals and all(p.distance(proposals[0]) <= 1 for p in proposals):
            measured[missing] = proposals[0]
    if "left" in measured and "right" in measured:
        seam = LineString([measured["left"], measured["right"]])
        if 1 <= seam.length <= 15:
            return seam.interpolate(seam.project(marker))
    return min(measured.values(), key=marker.distance, default=None)


def verify_number(items, road, footprints, project, coordinate, boundary, street, segment, cancelled, neighbor_roads,
                  *, image_match=None, strict_street=False, surveyed_openings=False):
    match = image_match or compare_marks
    priority = {reason: i for i, reason in enumerate(("needs_views", "needs_parallax", "literal_conflict",
                    "outside_segment", "outside_boundary", "needs_same_gate", "needs_gate_location",
                    "needs_third_camera", "ambiguous_street"))}
    reason = "needs_views"
    entrances = []
    for first, second in combinations(items, 2):
        if cancelled.is_set():
            break
        if first.get("rawLiteral") or second.get("rawLiteral"):
            continue
        if first["point"].distance(second["point"]) < 3 or first["digest"] == second["digest"] or (
                first.get("pano") and first["pano"] == second.get("pano")):
            continue
        if plate_literal(first) != plate_literal(second):
            if priority[reason] < priority["literal_conflict"]:
                reason = "literal_conflict"
            continue
        observed_opening = surveyed_openings and all((v.get("gateRef") or {}).get("wholeOpening") for v in (first, second))
        if surveyed_openings and not observed_opening:
            if priority["needs_same_gate"] > priority[reason]:
                reason = "needs_same_gate"
            continue
        result = match_readings([first, second], road, footprints, coordinate, "", street, require_literal=True,
                                allow_uncertain_outline=True)
        if result["status"] != "matched":
            if reason == "needs_views":
                reason = "needs_parallax"
            continue
        position = result["entrance"]
        marker = projected(position, project)
        if not in_segment(road, marker, segment):
            outcome = "outside_segment"
        elif not boundary.covers(Point(position["lng"], position["lat"])):
            outcome = "outside_boundary"
        elif not observed_opening and not match(result["facade"]):
            outcome = "needs_same_gate"
        else:
            views = (first, second)
            uses_door_reader = any(item.get("requireInnerDoor", bool(item.get("reader"))) for item in views)
            inner_door = [item.get("innerDoorEvidence") for item in views]
            if uses_door_reader and (not all(inner_door) or not match({"photos": inner_door})):
                if priority["needs_same_gate"] > priority[reason]:
                    reason = "needs_same_gate"
                continue
            has_gate_pair = all(item.get("gateHeading") is not None for item in views)
            evidence = [item.get("gateEvidence") for item in views] if has_gate_pair else inner_door
            gate = None
            if observed_opening and all("feet" in item["gateRef"] for item in views):
                gate = common_threshold(first, second, marker, road, footprints)
            elif has_gate_pair or uses_door_reader:
                bearings = [item["gateHeading"] for item in views] if has_gate_pair else [item["heading"] for item in inner_door]
                a, b = ({**item, "heading": heading} for item, heading in zip(views, bearings, strict=True))
                gate = entrance_pair(a, b, road, footprints, allow_uncertain_outline=True)
            outcome = "needs_gate_location"
            if (gate is not None and gate.distance(marker) <= 3 and road_position(road, gate)[2] == road_position(road, marker)[2]
                    and boundary.covers(Point(*coordinate(gate).values())) and in_segment(road, gate, segment)
                    and all(evidence) and (not has_gate_pair or match({"photos": evidence}))):
                if (neighbor_roads is not None and (strict_street or not (first["coded"] and second["coded"]))
                        and neighbor_roads.distance(gate) < road.distance(gate) + 2):
                    outcome = "ambiguous_street"
                else:
                    observations = sorted((first, second), key=lambda item: not bool(item.get("appearance")))
                    uncertain = not observed_opening and (outline_uncertain(marker, footprints) or outline_uncertain(gate, footprints))
                    entrances.append((gate, result["facade"], [item["photoId"] for item in observations],
                                      plate_literal(first), uncertain, observations))
                    outcome = "needs_third_camera" if uncertain else outcome
        if priority[outcome] > priority[reason]:
            reason = outcome
    if any(a[0].distance(b[0]) > 2 or a[3] != b[3] for a, b in combinations(entrances, 2)):
        return "conflict", None
    for gate, facade, ids, _, uncertain, _ in entrances:
        if not uncertain:
            return None, (gate, facade, ids)
    # Two pairs must share an observation and span three distinct physical cameras.
    for a, b in combinations(entrances, 2):
        if len(set(a[2]) & set(b[2])) != 1:
            continue
        observations = {item["photoId"]: item for item in a[5] + b[5]}
        if any(x["point"].distance(y["point"]) < 3 or x["digest"] == y["digest"] or
               x.get("pano") and x["pano"] == y.get("pano") for x, y in combinations(observations.values(), 2)):
            continue
        photos = dict(zip(a[2], a[1]["photos"]))
        photos.update(zip(b[2], b[1]["photos"]))
        facade = {**a[1], "photos": list(photos.values()), "outlineStatus": "pending"}
        return None, (a[0], facade, list(photos))
    return reason, None


def summary(report):
    return {"id": report["street"], "name": label(report["street"]), "state": report["state"],
            "counts": report["counts"], "usage": report["usage"],
            **{field: report[field] for field in ("sources", "availableFrames", "completedFrames", "failedFrames")}}
