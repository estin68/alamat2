"""Connect a street's mapped households to street-view observations."""
import hashlib
import json
import os
from collections import defaultdict
from itertools import combinations
from math import floor, hypot
from pathlib import Path

from shapely import get_coordinates, transform, union_all
from shapely.geometry import LineString, Point, mapping, shape
from shapely.ops import nearest_points

from address_photo_evidence import reviewed_street_views, uploaded_plate_views
from map_address_registry import list_map_addresses
from street_survey import projected, road_position, survey_conflict
from survey_ledger import encode


def scope(result):
    return {"kind": "frontage", "street": result["street"], "postcode": result["postcode"],
            "revision": result["rangeRevision"]}


def selected_row(route, postcode):
    path = os.environ.get("ALAMAT_FRONTAGE_ROW")
    if not path:
        return None
    selection = json.loads(Path(path).read_text())
    if (selection["street"], selection["postcode"]) != (route.street, postcode):
        return None
    line, start, end = selection["span"]
    side = selection["side"]
    if (type(line) is not int or not 0 <= line < len(route.road.geoms) or side not in (-1, 1)
            or not 0 <= start < end <= route.road.geoms[line].length):
        raise ValueError("街景核对范围无效。")
    return {"span": [line, start, end], "side": side}


def street_face(outline, road):
    """Return the front wall that runs along the road, ignoring shallow roof appendages."""
    vertices = [Point(xy) for xy in outline.exterior.coords]
    distances = [road.distance(p) for p in vertices]
    depth = max(distances) - min(distances)
    if depth < 4 or outline.area < 28:
        return None
    near = min(distances) + min(4, max(2.5, depth * .15))
    faces = []
    for a, b in zip(vertices, vertices[1:]):
        length = a.distance(b)
        span = abs(road.project(b) - road.project(a))
        if max(road.distance(a), road.distance(b)) <= near and span >= max(3.5, .85 * length):
            faces.append((span, LineString([a, b])))
    return max(faces, key=lambda item: item[0])[1] if faces else None


def group_row_frontages(features, route, row):
    """Use independent street-facing structures as targets for an already bounded row."""
    from map_range import feature

    index, start, end = row["span"]
    road = route.road.geoms[index]
    cells = [(f, transform(shape(f["geometry"]), route.project, interleaved=False)) for f in features
             if f["properties"]["kind"] == "house" and f["properties"].get("estimated")
             and not f["properties"].get("registered")]
    cells_by_id = {f["properties"]["id"]: cell for f, cell in cells}
    supports = []
    for outline in route.outlines:
        roof = transform(outline, route.project, interleaved=False)
        line, _, side = road_position(route.road, roof.representative_point())
        if not line.equals(road) or side != row["side"]:
            continue
        face = street_face(roof, road)
        if face is None:
            continue
        lo, hi = sorted(road.project(Point(xy)) for xy in face.coords)
        if hi < start or lo > end:
            continue
        supports.append((lo, hi, roof, face))

    grouped, retained = [], []
    covered = set()
    for lo, hi, roof, face in sorted(supports, key=lambda item: item[0]):
        pieces = [f for f, cell in cells if roof.intersection(cell).area >= .12 * cell.area]
        if not pieces:
            continue
        if not start <= (lo + hi) / 2 <= end:
            # The edge of an adjacent footprint can enter the selection.
            covered.update(f["properties"]["id"] for f in pieces
                           if not start <= road.project(cells_by_id[f["properties"]["id"]].centroid) <= end
                           or roof.covers(cells_by_id[f["properties"]["id"]].representative_point()))
            continue
        # A long shared roof or two competing front walls cannot establish a single entrance.
        if hi - lo > 24 or any(other is not roof and min(hi, b) - max(lo, a) > .4 * (hi - lo)
                                for a, b, other, _ in supports):
            continue
        ids = sorted(f["properties"]["id"] for f in pieces)
        key = "front/" + hashlib.sha256(roof.normalize().wkb).hexdigest()[:20]
        grouped.append(feature(roof, route.coordinate, kind="house", id=key, estimated=True, needsReview=True,
                               street=route.street, rowId=pieces[0]["properties"]["rowId"], fragmentIds=ids,
                               frontWall=[route.coordinate(Point(xy)) for xy in face.coords]))
        covered.update(ids)
    for f in features:
        if f["properties"].get("id") not in covered:
            retained.append(f)
    return retained + grouped


def prepare_range(result, route, store):
    features = result["geometry"]["features"]
    row = selected_row(route, result["postcode"])
    if row:
        result["scanScope"] = row
        index, start, end = row["span"]
        road = route.road.geoms[index]

        def within(outline):
            center = shape(outline).representative_point()
            line, station, side = road_position(route.road, projected(center.coords[0], route.project))
            return line.equals(road) and side == row["side"] and start <= station <= end

        features = [f for f in features if f["properties"]["kind"] in ("house", "unresolved") and within(f["geometry"])]
        features = group_row_frontages(features, route, row)
        if features:
            result["bounds"] = list(union_all([shape(f["geometry"]) for f in features]).bounds)
    revision = hashlib.sha256(encode([6 if row else 2, result["street"], result["postcode"], row, result["boundary"], features]).encode())
    result["rangeRevision"] = revision.hexdigest()[:32]
    spec = scope(result)
    try:
        return json.loads(store.get(store.identity(spec))["spec"])["range"]
    except ValueError:
        pass

    path = Path(store.namespace)
    houses = [f for f in features if f["properties"]["kind"] == "house"]
    others = [f for f in features if f["properties"]["kind"] not in ("house", "row")]
    proposals = [(f, shape(f["geometry"])) for f in houses]
    records = [r for r in list_map_addresses({}, path)["records"]
               if r.get("approachStreet") == route.street and r["postcode"] == result["postcode"] and r.get("footprint")
               and (row is None or within(r["footprint"]))]
    saved = []
    for record in records:
        outline = shape(record["footprint"])
        if any(outline.intersection(shape(other["footprint"])).area * 111320 ** 2 > .5
               for other in records if other is not record):
            continue
        matches = [(f, outline.intersection(cell).area) for f, cell in proposals if outline.intersects(cell)]
        best, overlap = max(matches, key=lambda pair: pair[1], default=(None, 0))
        saved.append({"type": "Feature", "geometry": record["footprint"], "properties": {
            "kind": "house", "id": "saved/" + record["id"], "registered": True, "estimated": False,
            "street": route.street, "rowId": best["properties"]["rowId"] if overlap else "saved/" + record["id"],
        }})
    occupied = union_all([shape(f["geometry"]) for f in saved])
    houses = list(saved)
    for feature, outline in proposals:
        overlap = outline.intersection(occupied).area
        if overlap * 111320 ** 2 <= .5:
            houses.append(feature)
        elif overlap < .85 * outline.area:
            remaining = outline.difference(occupied)
            # A clipped piece has lost the evidence for its original frontage.
            if remaining.area * 111320 ** 2 >= 20:
                others.append({**feature, "geometry": mapping(remaining), "properties": {
                    **feature["properties"], "kind": "unresolved", "label": "分界待核"}})
    for i, feature in enumerate(houses, 1):
        props = feature["properties"]
        center = shape(feature["geometry"]).representative_point()
        _, _, side = road_position(route.road, projected(center.coords[0], route.project))
        houses[i - 1] = {**feature, "properties": {**props, "candidateId": props["id"], "ordinal": i, "side": side}}
    result["geometry"] = {**result["geometry"], "features": others + houses}
    result["totals"] = {"mapped": len(saved), "estimated": len(houses) - len(saved),
                        "unresolved": sum(f["properties"]["kind"] == "unresolved" for f in others)}
    return result


class StreetFrontages:
    def __init__(self, route, spec, records):
        self.route = route
        self.cells = {}
        self.targets = defaultdict(list)
        self.preferred_views = {}
        self.faces = {}
        for feature in spec["range"]["geometry"]["features"]:
            props = feature["properties"]
            if props["kind"] != "house":
                continue
            key = props["id"]
            outline = transform(shape(feature["geometry"]), route.project, interleaved=False)
            saved = records.get(key, {})
            point = route.point({"point": saved["point"]}) if saved.get("point") else outline.representative_point()
            line, station, side = road_position(route.road, point)
            foot = line.interpolate(station)
            aim = point if saved else nearest_points(outline, foot)[0]
            if not saved:
                # Aim through the front, towards the middle of the building, avoiding the corner of the outline.
                face = LineString([foot, point]).intersection(outline)
                if face.length:
                    aim = nearest_points(face, foot)[0]
            index = list(route.road.geoms).index(line)
            limits = [line.project(Point(vertex)) for vertex in get_coordinates(outline)]
            if props.get("frontWall"):
                wall = LineString([route.point({"point": p}) for p in props["frontWall"]])
                self.faces[key] = wall
                aim = wall.interpolate(.5, normalized=True)
                limits = [line.project(Point(xy)) for xy in wall.coords]
                station = line.project(aim)
            self.cells[key] = (line, side, min(limits), max(limits), aim, outline)
            if not saved.get("hasEvidence"):
                if saved.get("viewpoint"):
                    self.preferred_views[key] = saved["viewpoint"]
                start = min(floor(station / 32) * 32, max(0, line.length - .01))
                span = (index, start, min(start + 32, line.length))
                self.targets[span].append((station, side, aim, key))

    def owner(self, location):
        road, station, side = road_position(self.route.road, location)
        setback = road.distance(location)
        matches = [key for key, (line, frontage_side, lo, hi, aim, outline) in self.cells.items()
                   if line.equals(road) and side == frontage_side and lo <= station <= hi
                   and 1 <= setback <= line.distance(aim) + 5
                   and outline.distance(location) <= 9]
        return matches[0] if len(matches) == 1 else None

    def owns_opening(self, key, evidence, threshold):
        """The plate-side jamb can be on the party wall. Locate the opening between its jambs."""
        from facade_index import entrance_pair
        from google_survey_capture import center, image_ray

        if len(evidence) != 2 or key not in self.cells:
            return False
        views = []
        for obs in evidence:
            gate = obs.get("gate")
            if not gate or not gate.get("wholeOpening"):
                return False
            pose = gate["pose"]
            heading, _ = image_ray(pose, *center(gate["box"]))
            views.append({"point": self.route.point(pose), "heading": heading,
                          "digest": gate["digest"], "pano": pose["pano"]})
        middle = entrance_pair(*views, self.route.road, [], allow_uncertain_outline=True)
        if middle is None or self.owner(middle) != key:
            return False
        road, side, lo, hi, _, outline = self.cells[key]
        line, at, found_side = road_position(self.route.road, threshold)
        return (line.equals(road) and found_side == side and lo - 2 <= at <= hi + 2
                and outline.distance(threshold) <= 9)


def saved_rows(path, spec):
    address_ids = {f["properties"]["id"] for f in spec["range"]["geometry"]["features"]
                   if f["properties"].get("registered")}
    if not address_ids:
        return {}
    locality = spec["range"]["locality"]
    context = (spec["postcode"], locality, spec["street"])
    uploads = {r["number"]: r["plate"] for r in uploaded_plate_views(path, *context)}
    reviews = {r["number"]: r["review"] for r in reviewed_street_views(path, *context)}
    result = {}
    for record in list_map_addresses({}, path)["records"]:
        key = "saved/" + record["id"]
        if key not in address_ids:
            continue
        number = record["houseNumber"]
        photo, review = uploads.get(number, {}), reviews.get(number, {})
        proof = record.get("surveyProof", {})
        result[key] = {"candidateId": key, "number": number, "literal": proof.get("literal") or
                       photo.get("literal") or review.get("literal") or number,
                       "point": record["entrance"], "addressId": record["id"], "status": "reused",
                       "viewpoint": record.get("viewpoint") or review.get("viewpoint"),
                       "evidence": proof.get("evidence", []), "savedPhoto": photo_identity(photo),
                       "hasEvidence": bool(proof.get("evidence") or photo.get("photos"))}
    return result


def photo_identity(photo):
    if not photo.get("photos"):
        return None
    return photo.get("photoId") or hashlib.sha256(encode(photo["photos"]).encode()).hexdigest()


def house_rows(spec, saved, parts):
    by_house = defaultdict(list)
    unassigned = set()
    clue_reads = defaultdict(list)
    for part in parts:
        for row in part["doors"]:
            key = row.get("candidateId")
            if key:
                by_house[key].append(row)
            else:
                unassigned.add(row["number"])
                if row.get("reading"):
                    clue_reads[row["number"]].append(row)
    houses = []
    for f in spec["range"]["geometry"]["features"]:
        key = f["properties"].get("candidateId")
        if not key:
            continue
        rows = by_house[key]
        old = saved.get(key)
        numbers = {r["number"] for r in rows if not r.get("rawLiteral")}
        if old:
            numbers.add(old["number"])
        paired = [r for r in rows if r["status"] == "paired" and r.get("point")]
        disagreement = any(a["literal"] != b["literal"] or
                           hypot(a["point"]["lng"] - b["point"]["lng"], a["point"]["lat"] - b["point"]["lat"]) * 111320 > 2
                           for a, b in combinations(paired, 2))
        if len(numbers) > 1 or disagreement or any(survey_conflict(r) for r in rows):
            houses.append({"candidateId": key, "status": "conflict", "reason": "conflicting_readings"})
            unassigned.update(numbers)
            continue
        strongest = next((r for status in ("paired", "read") for r in rows
                          if r["status"] == status and not r.get("rawLiteral")), {})
        if old:
            if strongest.get("status") == "paired":
                houses.append({**old, **strongest, "readThisRun": True})
            elif strongest.get("reading") and not old.get("hasEvidence"):
                houses.append({**old, "literal": strongest["literal"], "reading": strongest["reading"],
                               "viewpoint": old.get("viewpoint") or strongest["viewpoint"], "readThisRun": True})
            else:
                houses.append(old)
        else:
            houses.append({"candidateId": key, "status": "pending", **strongest})
    seen = defaultdict(list)
    for row in houses:
        if row.get("number"):
            seen[row["number"]].append(row)
    for number, duplicates in seen.items():
        if len(duplicates) > 1:
            unassigned.add(number)
            for row in duplicates:
                key = row["candidateId"]
                row.clear()
                row.update(candidateId=key, status="conflict", reason="duplicate_number")
    clues = {}
    for number, rows in clue_reads.items():
        pairs = [r for r in rows if r["status"] == "paired"]
        if any(survey_conflict(r) for r in rows) or any(a["literal"] != b["literal"] or
               hypot(a["point"]["lng"] - b["point"]["lng"], a["point"]["lat"] - b["point"]["lat"]) * 111320 > 2
               for a, b in combinations(pairs, 2)):
            row = {k: v for k, v in rows[0].items() if k not in ("point", "displayPoint", "evidence")}
            clues[number] = {**row, "status": "conflict", "reason": "conflicting_entrances"}
        else:
            clues[number] = (pairs or rows)[0]
    return houses, sorted(unassigned - {r.get("number") for r in houses}), clues
