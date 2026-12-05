"""Reconcile a contiguous terrace against its private street entrances after satellite tiles overlap."""

import hashlib
import math
from dataclasses import dataclass
from io import BytesIO
from statistics import median
from uuid import NAMESPACE_URL, uuid5

from PIL import Image, ImageDraw
from shapely import get_parts, union_all
from shapely.geometry import LineString, Point, Polygon, mapping, shape

from house_number_vision import object_schema
from house_survey_geometry import coordinate
from house_survey_google import SurveyError, Tile, ZOOM, open_frame, world
from street_view_geometry import SIZE, angular_gap, azimuth, image_ray, make_pose

UNIT = {"type": "integer", "minimum": 0, "maximum": 1000}
POINT = {"type": "array", "minItems": 2, "maxItems": 2, "items": UNIT}
OBSERVATION = object_schema({"view": {"type": "integer", "minimum": 1}, "leftPost": POINT, "rightPost": POINT})
HOUSE = object_schema(
    {
        "gateCue": {"type": "string"},
        "views": {"type": "array", "minItems": 1, "maxItems": 4, "items": OBSERVATION},
        "rightFront": UNIT,
        "rightRear": UNIT,
        "dividerCue": {"type": "string"},
    }
)
GATE_ROW = object_schema(
    {"complete": {"type": "boolean"}, "homes": {"type": "array", "maxItems": 24, "items": HOUSE}}
)


@dataclass
class Row:
    geo: object
    scope: object
    road: object
    prior: list
    u: tuple
    n: tuple
    left: float
    right: float
    front: float
    back: float

    @classmethod
    def from_targets(cls, geo, items):
        local = [geo.polygon(item) for item in items]
        # Close sub-metre drafting seams between adjoining roofs; never cross a road or service lane.
        outline = union_all(local)
        if outline.geom_type != "Polygon":
            outline = outline.buffer(0.45, join_style="mitre").buffer(-0.45, join_style="mitre")
        outline = outline.intersection(geo.local(geo.area))
        if outline.geom_type != "Polygon" or outline.is_empty or outline.interiors:
            return None
        roads = [geo.local(LineString(item["road"])) for item in items if item.get("road")]
        if not roads:
            return None
        road = max(roads, key=lambda r: r.length)
        center = outline.representative_point()
        t = road.project(center)
        p, q = road.interpolate(max(0, t - 2)), road.interpolate(min(road.length, t + 2))
        length = p.distance(q)
        if length < 0.5:
            return None
        u = (q.x - p.x) / length, (q.y - p.y) / length
        n = -u[1], u[0]
        curb = road.interpolate(t)
        if n[0] * (center.x - curb.x) + n[1] * (center.y - curb.y) < 0:
            n, u = (-n[0], -n[1]), (-u[0], -u[1])
        coords = list(outline.exterior.coords)
        along = [x * u[0] + y * u[1] for x, y in coords]
        inward = [x * n[0] + y * n[1] for x, y in coords]
        a, b, c, d = min(along), max(along), min(inward), max(inward)
        if not 10 <= b - a <= 92 or not 5 <= d - c <= 45 or not 1 <= road.distance(outline) <= 23:
            return None
        if any(
            abs(u[0] * (x - p.x) + u[1] * (y - p.y)) > 2 and abs(n[0] * (x - p.x) + n[1] * (y - p.y)) > 4
            for x, y in road.coords
            if a - 3 <= x * u[0] + y * u[1] <= b + 3
        ):
            return None
        return cls(geo, outline, road, items, u, n, a, b, c, d)

    def axis(self, point):
        return point.x * self.u[0] + point.y * self.u[1], point.x * self.n[0] + point.y * self.n[1]

    def point(self, along, inward):
        return Point(along * self.u[0] + inward * self.n[0], along * self.u[1] + inward * self.n[1])

    def key(self):
        return hashlib.sha256(self.scope.normalize().wkb + self.road.normalize().wkb).hexdigest()

    def stations(self):
        width = self.right - self.left
        divisions = math.ceil(width / 6)
        return [
            self.geo.unproject(
                self.road.interpolate(
                    self.road.project(self.point(self.left + width * i / divisions, self.front))
                )
            )
            for i in range(divisions + 1)
        ]

    def satellite(self, provider):
        center = self.geo.unproject(self.scope.centroid)
        tile = Tile(*world(center["lng"], center["lat"]))
        corners = []
        for u, n in [
            (self.left, self.back),
            (self.left, self.front),
            (self.right, self.front),
            (self.right, self.back),
        ]:
            point = self.geo.unproject(self.point(u, n))
            corners.append(tile.pixel((point["lng"], point["lat"])))
        if any(not 0 <= value <= SIZE for corner in corners for value in corner):
            return None
        raw = provider.request(
            "staticmap",
            provider.map_key,
            {
                "center": tile.center,
                "zoom": ZOOM,
                "size": "640x640",
                "scale": 2,
                "maptype": "satellite",
                "format": "png",
            },
            "satellite",
            missing=True,
        )
        if raw is None:
            return None
        quad = tuple(value * 2 for corner in corners for value in corner)
        with open_frame(raw, native=True) as source:
            if source.size != (SIZE * 2, SIZE * 2):
                raise SurveyError("invalid_image", "卫星影像尺寸不正确。", 503)
            with source.convert("RGB") as rgb:
                return rgb.transform(
                    (1000, 380), Image.Transform.QUAD, quad, Image.Resampling.BICUBIC
                )


def rows_to_review(geo, plan):
    homes, gaps, _ = plan
    seeds = [
        g
        for g in gaps
        if g.get("issue") != "satellite_gap"
        and g.get("road")
        and geo.polygon(g).intersection(geo.local(geo.area)).area >= 16
    ]
    remaining = {i: h for i, h in enumerate([*seeds, *homes])}
    rows = []
    for i in range(len(seeds)):
        seed = remaining.pop(i, None)
        if not seed:
            continue
        road = geo.local(LineString(seed["road"]))
        seed_poly = geo.polygon(seed)
        middle = seed_poly.representative_point()
        t = road.project(middle)
        a, b = road.interpolate(max(0, t - 2)), road.interpolate(min(road.length, t + 2))
        heading = azimuth(a, b)

        def side(p):
            return (b.x - a.x) * (p.y - a.y) - (b.y - a.y) * (p.x - a.x)

        group = [seed]
        joined = seed_poly
        while True:
            neighbor = None
            for k, h in remaining.items():
                poly = geo.polygon(h)
                if poly.distance(joined) > 1.9 or side(poly.representative_point()) * side(middle) <= 0:
                    continue
                neighbor_road = geo.local(LineString(h["road"]))
                angle = angular_gap(
                    heading, azimuth(Point(neighbor_road.coords[0]), Point(neighbor_road.coords[-1]))
                )
                if min(angle, 180 - angle) > 18 or neighbor_road.distance(middle) > road.distance(middle) + 6:
                    continue
                if (
                    max(
                        joined.union(poly).bounds[2] - joined.union(poly).bounds[0],
                        joined.union(poly).bounds[3] - joined.union(poly).bounds[1],
                    )
                    > 92
                ):
                    continue
                neighbor = k, poly
                break
            if neighbor is None:
                break
            k, poly = neighbor
            group.append(remaining.pop(k))
            joined = joined.union(poly)
        row = Row.from_targets(geo, group)
        if row:
            rows.append(row)
    return rows


def inspect_row(provider, row, overhead, views):
    # All coordinates on the satellite strip and the street photos have explicit, separate frames.
    strip = overhead.copy()
    draw = ImageDraw.Draw(strip)
    for x in range(0, 1000, 50):
        for y in (0, 352):
            draw.line([(x, y), (x, y + 12)], fill="yellow", width=2)
            draw.text(
                (min(x + 2, 965), y + 1),
                str(x),
                fill="white",
                stroke_width=2,
                stroke_fill="black",
                font_size=13,
            )
    context = []
    images = []
    for i, view in enumerate(views, 1):
        pose = view["pose"]
        u, _ = row.axis(row.geo.local_point(pose["point"]))
        station = round(1000 * (u - row.left) / (row.right - row.left))
        context.append(
            f"V{i} camera at overhead x={station} looking straight from the street toward the back of the houses."
        )
        with Image.open(BytesIO(view["raw"])) as frame:
            photo = frame.convert("RGB")
        draw = ImageDraw.Draw(photo)
        draw.text(
            (8, 7), f"V{i}   x={station}", fill="white", stroke_width=2, stroke_fill="black", font_size=22
        )
        images.append(photo)
    prompt = (
        "Verify this one row of adjoining homes, in street-view left-to-right order. FIRST image is a rectified "
        "Google satellite strip of the row: left/right coordinate 0..1000, the public street at the BOTTOM, the "
        "back at the TOP. Narrow yellow tick marks give the x scale. Remaining images V1,V2,... are ordered "
        "Google Street View panoramas facing the houses from distinct positions on that same street. Their "
        "visible fields overlap. Camera x coordinates indicate where the camera stood, not a unit or a gate. "
        "Count each independently accessed home exactly once. Follow each gate/driveway to its own yard and "
        "front door; neighboring gates with different driveways and homes on either side of one pillar count "
        "separately. Two leaves of one gate, a side door, a public alley, a bin and side-street entries do not. "
        "Exclude homes beyond the selected ends. Use stable posts, door, walls, roof, and colors across photos "
        "to de-duplicate; do not transcribe or infer numbers or infer homes from regular spacing. "
        "For each confirmed home give an English gateCue and its best views (at least one). In each view, specify "
        "the ground-level leftPost and rightPost of the gate opening scaled 0..1000 x,y from the top left of THAT "
        "SQUARE STREET PHOTO. Prefer the clearest near-frontal view; include another where both piers are visible. "
        "For its RIGHT divider give the x position crossing the FRONT and REAR edges of the FIRST satellite strip, "
        "each as a single 0..1000 integer. Follow visible shared side walls, eaves and fence junctions; trace "
        "angled and offset dividers. These are roof/property edges, not gate edges or gate midpoints. "
        "A gate near its neighbor's can be near the boundary. Last home's rightFront and rightRear must be 1000 "
        "when it reaches the end of the row. Give a short visual dividerCue. Set complete false if unable to "
        "account for the whole visible row or distinguish where its properties divide.\n" + "\n".join(context)
    )
    try:
        return provider.vision(
            "street_frontage_boundaries", GATE_ROW, prompt, strip, 6500, extra=images, image_limit=1200
        )
    finally:
        strip.close()
        for image in images:
            image.close()


def collect_views(provider, row):
    """Use distinct panoramas on the public street facing this row."""
    heading = math.degrees(math.atan2(*row.n))
    stops = {}
    for where in row.stations():
        stop = provider.metadata(where)
        candidates = [stop] if stop else []
        census = hasattr(row,"street_shift")
        if census and not stop:
            station = row.geo.local_point(where)
            for delta in (-8, 8):
                shifted = Point(station.x+delta*row.n[0],station.y+delta*row.n[1])
                alternative = provider.metadata(row.geo.unproject(shifted))
                if alternative:
                    candidates.append(alternative)
        for candidate in candidates:
            if candidate["pano"] in stops:
                continue
            camera = row.geo.local_point(candidate["point"])
            along, inward = row.axis(camera)
            if (row.road.distance(camera) <= (16 if census else 6) and (census or inward < row.front)
                    and row.left-4 <= along <= row.right+4):
                stops[candidate["pano"]] = (along, candidate)
    views = []
    for _, stop in sorted(stops.values(), key=lambda item: item[0]):
        pose = make_pose(stop, heading, -3, 100)
        shot = getattr(provider, "frontage_frame", provider.frame)(pose, kind="frontage_frame")
        if shot:
            views.append({"pose": pose, "raw": shot[1]})
    return views


def post_ray(row, pose, pixel):
    yaw, elevation = image_ray(pose, *(p * SIZE / 1000 for p in pixel))
    if not -65 < elevation < -4:
        raise ValueError("Gate post base is not visible.")
    yaw = math.radians(yaw)
    direction = math.sin(yaw), math.cos(yaw)
    station = row.geo.local_point(pose["point"])
    distance = 2.55 / math.tan(math.radians(-elevation))
    return station, direction, Point(station.x + distance * direction[0], station.y + distance * direction[1])


def locate_post(rays):
    # Intersect sightlines where there is usable parallax; retain the floor-height
    # estimate from the most frontal observation for gates seen from one station.
    intersections = []
    for i, (a, (ax, ay), estimate_a) in enumerate(rays):
        for b, (bx, by), estimate_b in rays[i + 1 :]:
            det = ax * by - ay * bx
            if abs(det) < 0.20 or a.distance(b) < 1.5:
                continue
            distance = ((b.x - a.x) * by - (b.y - a.y) * bx) / det
            distance_b = ((b.x - a.x) * ay - (b.y - a.y) * ax) / det
            intersection = Point(a.x + distance * ax, a.y + distance * ay)
            if (
                2 <= distance <= 25
                and 2 <= distance_b <= 25
                and intersection.distance(estimate_a) <= 7
                and intersection.distance(estimate_b) <= 7
            ):
                intersections.append(intersection)
    if intersections:
        return Point(median(p.x for p in intersections), median(p.y for p in intersections))
    return rays[0][2]


def gate_opening(row, item, views):
    evidence = []
    seen = set()
    for observation in item["views"]:
        index = observation["view"]
        if type(index) is not int or not 1 <= index <= len(views):
            raise ValueError("Unknown panorama.")
        view = views[index - 1]
        pose = view["pose"]
        if pose["pano"] in seen:
            raise ValueError("Repeated panorama.")
        seen.add(pose["pano"])
        left, right = observation["leftPost"], observation["rightPost"]
        if any(
            not isinstance(post, (tuple, list))
            or len(post) != 2
            or any(type(value) not in (int, float) or not 0 <= value <= 1000 for value in post)
            for post in (left, right)
        ):
            raise ValueError("Gate post coordinates must lie within the image.")
        if right[0] - left[0] < 24 or abs(left[1] - right[1]) > 100:
            raise ValueError("No distinct pair of gate posts.")
        evidence.append(
            {
                "pose": pose,
                "leftPost": left,
                "rightPost": right,
                "sha256": hashlib.sha256(view["raw"]).hexdigest(),
            }
        )
    evidence.sort(key=lambda v: abs((v["leftPost"][0] + v["rightPost"][0]) / 2 - 500))
    edges = [
        locate_post([post_ray(row, v["pose"], v[post]) for v in evidence]) for post in ("leftPost", "rightPost")
    ]
    (lo, front), (hi, other_front) = map(row.axis, edges)
    if not 1.6 <= hi - lo <= 13 or abs(front - other_front) > 5:
        raise ValueError("The projected posts do not describe a private gate.")
    return lo, hi, (front + other_front) / 2, evidence


def revised_targets(row, result, views):
    """Accept a partition only if its cells can be tied one-to-one to ordered physical gates."""
    homes = result.get("homes") or []
    if not result.get("complete") or len(homes) < max(2, sum(not h.get("issue") for h in row.prior)):
        return []
    try:
        gates = [gate_opening(row, home, views) for home in homes]
        if homes[-1]["rightFront"] != 1000 or homes[-1]["rightRear"] != 1000:
            return []
        span = row.right - row.left
        cuts = [(row.left, row.left)]
        for i, item in enumerate(homes[:-1]):
            left, right = gates[i], gates[i + 1]
            if (right[0] + right[1] - left[0] - left[1]) / 2 < 2.4 or left[1] - right[0] > 1.5:
                return []
            for v in left[3]:
                for w in right[3]:
                    if v["pose"]["pano"] == w["pose"]["pano"] and v["rightPost"][0] > w["leftPost"][0] + 18:
                        return []
            front = row.left + span * item["rightFront"] / 1000
            rear = row.left + span * item["rightRear"] / 1000
            # Where the two openings meet, their shared pillar fixes the street edge.
            lower, upper = left[1], right[0]
            measured = (lower + upper) / 2 if upper - lower < 1 else max(lower, min(upper, front))
            if abs(measured - front) > 6:
                return []
            cuts.append((measured, rear))
        cuts.append((row.right, row.right))
        targets = []
        for i, (home, (lo, hi, inward, evidence)) in enumerate(zip(homes, gates)):
            lf, lr = cuts[i]
            rf, rr = cuts[i + 1]
            center = (lo + hi) / 2
            if min(rf - lf, rr - lr) < 2 or not lf <= center <= rf:
                return []
            cell = Polygon(
                [
                    row.point(lf, row.front),
                    row.point(rf, row.front),
                    row.point(rr, row.back),
                    row.point(lr, row.back),
                ]
            )
            footprint = row.scope.intersection(cell)
            parts = [p for p in get_parts(footprint) if p.geom_type == "Polygon" and p.area > 0.05]
            if len(parts) != 1 or parts[0].area < 16:
                return []
            footprint = parts[0]
            depth = min(row.back - 0.2, max(row.front + 0.2, inward))
            entrance = LineString([row.point(lo, depth), row.point(hi, depth)]).intersection(footprint)
            pieces = [e for e in get_parts(entrance) if e.geom_type == "LineString"]
            if not pieces:
                return []
            edge = max(pieces, key=lambda e: e.length)
            if edge.length < max(1.8, (hi - lo) * 0.45) or abs(inward - depth) > 4:
                return []
            target = {
                "id": uuid5(NAMESPACE_URL, f"alamat/frontage/{row.key()}/{i}").hex,
                "geometry": mapping(row.geo.geographic(footprint)),
                "anchor": coordinate(row.geo.geographic(footprint.representative_point())),
                "road": mapping(row.geo.geographic(row.road))["coordinates"],
                "frontage": mapping(row.geo.geographic(edge))["coordinates"],
                "facade": None,
                "issue": None,
                "gateBoundary": {
                    "cue": home["gateCue"],
                    "divider": home["dividerCue"],
                    "point": row.geo.unproject(row.point(center, inward)),
                    "views": evidence,
                },
            }
            row.geo.target(target)
            targets.append(target)
        return targets
    except (KeyError, TypeError, IndexError, ValueError):
        return []


def review_row(provider, row):
    views = collect_views(provider, row)
    if len(views) < 2:
        return [], []
    overhead = row.satellite(provider)
    if overhead is None:
        return [], []
    with overhead:
        return revised_targets(row, inspect_row(provider, row, overhead, views), views), views


def replace_reviewed_rows(geo, start, plan, changes):
    homes, gaps, obstacles = plan
    changed = [h for row, targets in changes if targets for h in row.prior]
    if not changed:
        return plan
    ids = {h["id"] for h in changed}
    resolved = {shape(h["geometry"]).normalize().wkb for h in changed if h.get("issue")}
    retained = [h for h in homes if h["id"] not in ids]
    retained.extend(h for _, targets in changes for h in targets)
    return (
        geo.order(retained, start),
        [g for g in gaps if g["id"] not in ids],
        [p for p in obstacles if shape(p).normalize().wkb not in resolved],
    )
