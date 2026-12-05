"""Household outlines, walking order, and a bounded Street View camera search."""

from collections import defaultdict
from itertools import combinations
from math import atan2, cos, degrees, hypot, isfinite, radians, sin
from uuid import uuid4

from shapely import STRtree, get_parts, line_merge, transform
from shapely.affinity import translate
from shapely.geometry import LineString, Point, Polygon, mapping, shape
from shapely.ops import split, unary_union

from street_view_geometry import SIZE, angular_gap, azimuth, image_ray, make_pose, project_road

MIN_HOUSE_AREA = 8  # square metres
MAX_CAMERA_DISTANCE = 23
FRONTAL_ANGLE = 15
MAX_OBLIQUE_ANGLE = 55
OBLIQUE_STATION_MARGIN = 4


def facing_angle(camera, edge):
    """Deviation in degrees from the surface normal at the center of the frame."""
    first, last = (edge.interpolate(fraction, normalized=True) for fraction in (.45, .55))
    axis = azimuth(first, last)
    center = edge.interpolate(.5, normalized=True)
    return abs(90 - angular_gap(azimuth(camera, center), axis))


def door_station(road, edge, low, high):
    """Find where the facade's frontal axis meets the road within its own frontage."""
    center = edge.interpolate(.5, normalized=True)
    nearest = road.project(center)
    first, last = (edge.interpolate(fraction, normalized=True) for fraction in (.45, .55))
    dx, dy = last.y - first.y, first.x - last.x
    step = 2 * MAX_CAMERA_DISTANCE / first.distance(last)
    axis = LineString([(center.x - step * dx, center.y - step * dy),
                       (center.x + step * dx, center.y + step * dy)])
    crossings = [road.project(point) for point in get_parts(road.intersection(axis)) if point.geom_type == "Point"]
    return min((s for s in crossings if low <= s <= high), key=lambda s: center.distance(road.interpolate(s)),
               default=max(low, min(high, nearest)))


def position(value):
    if not isinstance(value, dict) or set(value) != {"lng", "lat"}:
        raise ValueError("Latitude and longitude are required.")
    for axis, limit in (("lng", 180), ("lat", 90)):
        n = value[axis]
        if type(n) not in (float, int) or not isfinite(n) or not -limit <= n <= limit:
            raise ValueError("Latitude or longitude is outside the valid range.")
    return Point(value["lng"], value["lat"])


def coordinate(point):
    return {"lng": round(point.x, 8), "lat": round(point.y, 8)}


def selection(value):
    try:
        if not isinstance(value, dict) or value.get("type") != "Polygon" or len(value["coordinates"]) != 1:
            raise ValueError
        ring = value["coordinates"][0]
        if not 4 <= len(ring) <= 1001 or ring[0] != ring[-1]:
            raise ValueError
        area = Polygon([position({"lng": x, "lat": y}) for x, y in ring])
        if not area.is_valid or area.is_empty:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ValueError("Draw an area whose boundary does not cross itself.") from None
    west, south, east, north = area.bounds
    if not (99 <= west < east <= 120 and .75 <= south < north <= 8):
        raise ValueError("Select a survey area in Malaysia.")
    if max(east - west, north - south) > .014:
        raise ValueError("Draw a smaller area and survey it in batches.")
    return area


def line(value):
    if not isinstance(value, (list, tuple)) or not 2 <= len(value) <= 80:
        raise ValueError("A line segment needs at least two points.")
    path = LineString([position({"lng": x, "lat": y}) for x, y in value])
    if path.is_empty or not path.is_simple or not path.length:
        raise ValueError("Invalid line segment.")
    return path


class SurveyGeometry:
    def __init__(self, area):
        self.area = area
        _, self.project, self.unproject, _ = project_road(area, [])

    def local(self, geom):
        return transform(geom, self.project, interleaved=False)

    def local_point(self, value):
        return self.local(position(value))

    def geographic(self, geom):
        origin, unit = self.unproject(Point(0, 0)), self.unproject(Point(1, 1))
        return transform(geom, lambda x, y: (origin["lng"] + x * (unit["lng"] - origin["lng"]),
                                             origin["lat"] + y * (unit["lat"] - origin["lat"])), interleaved=False)

    def polygon(self, target):
        return self.local(shape(target["geometry"]))

    @staticmethod
    def street_space(target, geom):
        shift = (target.get("gateBoundary") or {}).get("mapShift")
        if shift and any(shift):
            return translate(geom, xoff=-shift[0], yoff=-shift[1])
        return geom

    def camera_blockers(self, target, obstacles, neighbors):
        blockers = [self.street_space(target, self.local(shape(item))) for item in obstacles]
        blockers.extend(self.street_space(other, self.polygon(other)) for other in neighbors)
        return blockers

    def target(self, item):
        footprint = self.polygon(item)
        if (footprint.geom_type != "Polygon" or not footprint.is_valid or not MIN_HOUSE_AREA <= footprint.area <= 20_000):
            raise ValueError("The home outline could not be located.")
        road = self.local(line(item["road"]))
        front = self.local(line(item["frontage"]))
        door = self.local(line(item["facade"])) if item.get("facade") else None
        if not 1.8 <= front.length <= 45 or not footprint.buffer(1.5).covers(front):
            raise ValueError("The frontage edge must lie within this home.")
        front_point = front.interpolate(.5, normalized=True)
        station = road.project(front_point)
        roadside = road.interpolate(station)
        if not 1 <= roadside.distance(front_point) <= MAX_CAMERA_DISTANCE:
            raise ValueError("A street adjacent to this home is required.")
        if door is not None and (not footprint.buffer(1).covers(door) or door.length < 1):
            door = None
        return (self.street_space(item,footprint), self.street_space(item,road), self.street_space(item,front),
                self.street_space(item,door) if door is not None else None, station)

    def order(self, homes, start):
        start = self.local_point(start)
        geometry = []
        for home in homes:
            _, road, front, _, station = self.target(home)
            foot = road.interpolate(station)
            center = front.interpolate(.5, normalized=True)
            direction = azimuth(road.interpolate(max(0, station - 2)), road.interpolate(station + 2)) % 180
            geometry.append((foot, center, direction))

        neighbors = [set() for _ in homes]
        for i, j in combinations(range(len(homes)), 2):
            a, x, axis = geometry[i]
            b, y, other = geometry[j]
            cross = abs((b.x - a.x) * cos(radians(axis)) - (b.y - a.y) * sin(radians(axis)))
            same_side = (x.x - a.x) * (y.x - b.x) + (x.y - a.y) * (y.y - b.y) > 0
            if same_side and a.distance(b) <= 24 and cross <= 4 and min(abs(axis - other), 180 - abs(axis - other)) <= 25:
                neighbors[i].add(j)
                neighbors[j].add(i)

        rows, remaining = [], set(range(len(homes)))
        while remaining:
            component = set()
            pending = [min(remaining)]
            while pending:
                index = pending.pop()
                if index in remaining:
                    remaining.remove(index)
                    component.add(index)
                    pending.extend(neighbors[index] & remaining)
            axis = radians(geometry[min(component)][2])
            row = sorted(component, key=lambda n: (geometry[n][0].x * sin(axis) + geometry[n][0].y * cos(axis), n))
            rows.append(row)
        ordered, cursor = [], start
        while rows:
            _, index, reverse = min(
                (cursor.distance(geometry[row[end]][0]), index, end == -1)
                for index, row in enumerate(rows) for end in (0, -1))
            row = rows.pop(index)
            if reverse:
                row.reverse()
            ordered.extend(homes[i] for i in row)
            cursor = geometry[row[-1]][0]
        return ordered

    def plan(self, proposals, start):
        targets, gaps, obstacles = [], [], []
        for item in proposals:
            if item.get("censusRow") or item.get("censusInventory"):
                continue
            try:
                footprint = self.polygon(item)
            except (ValueError, KeyError, TypeError):
                continue
            if not footprint.is_valid or footprint.is_empty:
                continue
            item = {**item, "id": item.get("id") or uuid4().hex}
            if item.get("issue"):
                if shape(item["geometry"]).intersects(self.area):
                    gaps.append(item)
                elif item["issue"] != "satellite_gap":
                    obstacles.append(item["geometry"])
                continue
            try:
                _, _, front, _, _ = self.target(item)
                anchor = position(item["anchor"])
                if not self.polygon(item).covers(self.local(anchor)):
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                if self.area.intersects(shape(item["geometry"])):
                    gaps.append({**item, "issue": "uncertain_outline"})
                else:
                    obstacles.append(item["geometry"])
                continue
            if not self.area.covers(anchor):
                obstacles.append(item["geometry"])
                continue
            targets.append((item, footprint, front))

        # Exact duplicates from overlapping tiles are one proposal. Conflicting proposals
        # become one editable patch, including the entire extent of every disputed house.
        footprints = STRtree([poly for _, poly, _ in targets])
        kept = set()
        for i, (_, poly, front) in enumerate(targets):
            duplicate = False
            for j in footprints.query(poly):
                if j not in kept:
                    continue
                _, other, edge = targets[j]
                overlap = poly.intersection(other).area
                if overlap >= .72 * (poly.area + other.area - overlap) and front.hausdorff_distance(edge) <= 2.4:
                    duplicate = True
                    break
            if not duplicate:
                kept.add(i)
        nodes = [(targets[i][0], targets[i][1]) for i in sorted(kept)]
        refinements = defaultdict(list)
        for item, footprint, _ in targets:
            if item.get("refinedRow"):
                refinements[item["refinedRow"]].append(footprint)
        refined_rows = [(unary_union(parts), parts) for parts in refinements.values() if len(parts) >= 2]
        for gap in gaps:
            if gap["issue"] == "satellite_gap":
                continue
            footprint = self.polygon(gap)
            # An unsplit proposal from an overlapping tile can repeat an already resolved row.
            if gap["issue"] == "unresolved_row" and any(
                resolved.intersects(footprint) and footprint.difference(resolved).area <= 1
                and sum(part.intersection(footprint).area > 1 for part in parts) >= 2
                for resolved, parts in refined_rows
            ):
                continue
            nodes.append((gap, footprint))
        gaps = [gap for gap in gaps if gap["issue"] == "satellite_gap"]
        index = STRtree([poly for _, poly in nodes])
        remaining = set(range(len(nodes)))
        accepted = []
        for first in range(len(nodes)):
            if first not in remaining:
                continue
            remaining.remove(first)
            group, pending = [], [first]
            while pending:
                i = pending.pop()
                group.append(i)
                poly = nodes[i][1]
                for j in index.query(poly):
                    if j in remaining and poly.intersection(nodes[j][1]).area > 1:
                        remaining.remove(j)
                        pending.append(j)
            home, _ = nodes[first]
            if len(group) == 1 and not home.get("issue"):
                accepted.append(home)
                continue
            if len(group) > 1:
                members = [nodes[i][0] for i in sorted(group)]
                source = next((m for m in members if m.get("road")), home)
                merged = unary_union([shape(m["geometry"]) for m in members])
                issue = "unresolved_row" if any(m.get("issue") == "unresolved_row" for m in members) else "uncertain_outline"
                home = {**source, "geometry": mapping(merged), "issue": issue, "facade": None}
            gaps.append(home)
            obstacles.append(home["geometry"])
        return self.order(accepted, start), gaps, obstacles

    def stations(self, target, *, role="door", include_oblique=False):
        _, road, front, door, station = self.target(target)
        if role == "door" and door is None:
            return []
        low, high = sorted(road.project(Point(p)) for p in (front.coords[0], front.coords[-1]))
        if role == "door":
            station = door_station(road, door, low, high)
        offset = min(7, front.length * .42)
        samples = [road.interpolate(s) for s in dict.fromkeys(
            max(low, min(high, station + delta)) for delta in (0, -offset, offset))]
        if include_oblique:
            samples.extend(road.interpolate(s) for s in (low - 3, high + 3) if 0 < s < road.length)
        if role == "gate":
            center = front.interpolate(.5, normalized=True)
            across = samples[0]
            distance = across.distance(center)
            samples.append(Point(across.x + 3 * (across.x - center.x) / distance,
                                 across.y + 3 * (across.y - center.y) / distance))
        return [self.unproject(sample) for sample in samples]

    def unobstructed(self, camera, aim, blockers):
        if camera.distance(aim) < .5:
            return False
        sightline = LineString([camera, aim])
        return all(sightline.intersection(other).length < .4 for other in blockers)

    def camera_search(self, target, stops, blockers, *, role="door", include_oblique=False, witnessed_gates=()):
        footprint, road, front, door, station = self.target(target)
        edge = front if role == "gate" else door
        if edge is None:
            return [], [{**stop, "reason": "missing_facade"} for stop in stops]
        aim = edge.interpolate(.5, normalized=True)
        center = front.interpolate(.5, normalized=True)
        roadside = road.interpolate(station)
        low, high = sorted(road.project(Point(p)) for p in (front.coords[0], front.coords[-1]))
        left, right = road.interpolate(low), road.interpolate(high)
        dx, dy = right.x - left.x, right.y - left.y
        extent = hypot(dx, dy)
        allowance = OBLIQUE_STATION_MARGIN * extent
        usable, fallback, rejected = [], [], []
        for stop in stops:
            camera = self.local_point(stop["point"])
            foot = road.project(camera)
            # project() clamps to the end of a short road, even when the camera is on the next plot.
            along_chord = (camera.x - left.x) * dx + (camera.y - left.y) * dy
            in_front = low <= foot <= high and 0 <= along_chord <= extent**2
            reaches_front = (0 < foot < road.length and low - OBLIQUE_STATION_MARGIN <= foot <= high + OBLIQUE_STATION_MARGIN
                             and -allowance <= along_chord <= extent**2 + allowance)
            frontage_side = ((camera.x - center.x) * (center.x - roadside.x)
                             + (camera.y - center.y) * (center.y - roadside.y))
            angle = facing_angle(camera, edge)
            sightline = LineString([camera, aim])
            reason = None
            if footprint.covers(camera) or road.distance(camera) > 4:
                reason = "off_front_road"
            elif camera.distance(center) > MAX_CAMERA_DISTANCE:
                reason = "too_far"
            elif high - low < .5 or (not in_front and not reaches_front
                                     and not (role == "gate" and include_oblique and stop["pano"] in witnessed_gates)):
                reason = "outside_frontage"
            elif (frontage_side >= 0 or not self.unobstructed(camera, aim, blockers) or sightline.distance(front) > .8
                  or (not in_front and role == "door" and not sightline.crosses(front))):
                reason = "blocked_sightline"
            elif angle > MAX_OBLIQUE_ANGLE:
                reason = "angle_too_oblique"
            else:
                pose = self.shot(target, stop, role)
                if any(angular_gap(pose["heading"], azimuth(camera, Point(p))) > pose["fov"] / 2 for p in edge.coords):
                    reason = "facade_out_of_frame" if role == "door" else "gate_out_of_frame"
            if reason:
                rejected.append({**stop, "reason": reason})
                continue
            group = usable if in_front else fallback
            group.append((angle, camera.distance(aim), stop["pano"], stop))
        if usable and not include_oblique:
            rejected.extend({**stop, "reason": "outside_frontage"} for _, _, _, stop in fallback)
            fallback = []
        ranked = [*sorted(usable, key=lambda item: item[:3]), *sorted(fallback, key=lambda item: item[:3])]
        return [stop for _, _, _, stop in ranked], rejected

    def cameras(self, target, stops, blockers):
        return self.camera_search(target, stops, blockers)[0]

    def gate_cameras(self, target, stops, blockers, first_pose=None):
        usable, _ = self.camera_search(target, stops, blockers, role="gate")
        if first_pose is None:
            return usable
        _, _, front, _, _ = self.target(target)
        center = front.interpolate(.5, normalized=True)
        first_distance = self.local_point(first_pose["point"]).distance(center)

        def retreat(stop):
            change = self.local_point(stop["point"]).distance(center) - first_distance
            return (change < 1, abs(change - 3))

        return sorted(usable, key=retreat)

    def shot(self, target, stop, role):
        _, _, front, door, _ = self.target(target)
        camera = self.local_point(stop["point"])
        edge = front if role == "gate" else door
        if edge is None:
            raise ValueError("The direction of this home's front door is uncertain.")
        aim = edge.interpolate(.5, normalized=True)
        heading = azimuth(camera, aim)
        spread = max(angular_gap(heading, azimuth(camera, Point(p))) for p in edge.coords)
        fov = min(120, max(62, round(2 * spread + 14))) if role == "gate" else min(92, max(40, round(2 * spread + 8)))
        pitch = degrees(atan2(-1.0 if role == "gate" else -.9, camera.distance(aim)))
        return {**make_pose(stop, heading, pitch, fov), "aim": self.unproject(aim),
                "viewAngle": "frontal" if facing_angle(camera, edge) <= FRONTAL_ANGLE else "oblique"}

    def opening(self, target, pose, box, surface, blockers, *, whole_sign=False):
        normalized = image_box(box)
        if not normalized:
            return None
        _, _, front, door, _ = self.target(target)
        edge = front if surface == "gate" else door
        if edge is None:
            return None
        camera = self.local_point(pose["point"])
        x0, y0, x1, y1 = normalized
        margin = min(.35, edge.length * .12)
        center = (x0 + x1) / 2
        for x in ([x0, x1, center] if whole_sign else [center]):
            heading, _ = image_ray(pose, x * SIZE / 1000, y1 * SIZE / 1000)
            angle = radians(heading)
            ray = LineString([camera, Point(camera.x + 65 * sin(angle), camera.y + 65 * cos(angle))])
            hits = [hit for hit in get_parts(ray.intersection(edge)) if hit.geom_type == "Point"]
            if len(hits) != 1:
                return None
            point, = hits
            if not margin <= edge.project(point) <= edge.length - margin or not self.unobstructed(camera, point, blockers):
                return None
        return {k: round(v, 7) for k, v in self.unproject(point).items()}

    def revised(self, items, mode, vertices=None):
        sources = [self.polygon(item) for item in items]
        if mode == "split" and len(sources) == 1:
            pieces = list(get_parts(split(sources[0], self.local(line(vertices)))))
            if len(pieces) != 2:
                raise ValueError("Draw a divider that crosses both sides of the selected outline.")
        elif mode == "merge" and len(sources) == 2:
            merged = unary_union(sources)
            if merged.geom_type != "Polygon":
                # Outlines from different image tiles may leave a small seam between adjacent homes.
                merged = merged.buffer(.18).buffer(-.18)
            pieces = [merged]
        elif mode == "replace" and len(sources) == 1:
            pieces = [self.local(selection(vertices))]
        else:
            raise ValueError("Select the outline to correct.")

        source = next((item for item in items if item.get("road")), None)
        if source is None:
            raise ValueError("No frontage road is available here. Select an area with coverage.")
        road = self.local(line(source["road"]))
        revisions = []
        for piece in pieces:
            if piece.geom_type != "Polygon" or not piece.is_valid or piece.area < MIN_HOUSE_AREA:
                raise ValueError("Each updated home needs one valid, continuous outline.")
            boundary = piece.simplify(.10, preserve_topology=True).exterior
            edges = [LineString([a, b]) for a, b in zip(boundary.coords, list(boundary.coords)[1:])]
            front = min((edge for edge in edges if edge.length >= 1.8),
                        key=lambda edge: road.distance(edge.interpolate(.5, normalized=True)) + 2 / edge.length, default=None)
            if front is None:
                raise ValueError("The updated outline has no usable frontage edge.")
            walls = [self.local(line(h["facade"])).intersection(piece) for h in items if h.get("facade")]
            wall = line_merge(unary_union(walls))
            facade = wall if wall.geom_type == "LineString" and wall.length >= 1 else None
            item = {"id": items[0]["id"] if mode == "replace" else uuid4().hex, "geometry": mapping(self.geographic(piece)),
                    "road": source["road"], "street": source.get("street"), "anchor": self.unproject(piece.representative_point()),
                    "frontage": list(self.geographic(front).coords),
                    "facade": list(self.geographic(facade).coords) if facade is not None else None}
            self.target(item)
            revisions.append(item)
        return revisions


def image_box(value):
    if (not isinstance(value, (list, tuple)) or len(value) != 4
            or any(type(n) not in (int, float) or not 0 <= n <= 1000 for n in value)):
        return None
    x0, y0, x1, y1 = value
    return list(value) if x1 - x0 >= 3 and y1 - y0 >= 3 else None


def detail_pose(pose, box):
    x0, y0, x1, y1 = box
    heading, pitch = image_ray(pose, (x0 + x1) * SIZE / 2000, (y0 + y1) * SIZE / 2000)
    fov = max(12, min(round(pose["fov"] * .67), round(pose["fov"] * max(x1 - x0, y1 - y0) / 420)))
    if pose["fov"] - fov < 6 or angular_gap(pose["heading"], heading) > pose["fov"] / 2:
        return None
    return make_pose(pose, heading, pitch, fov)
