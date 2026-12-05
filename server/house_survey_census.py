"""Street-side windows, independent gate ownership, and shared housing boundaries."""

import json
import math
from dataclasses import dataclass
from itertools import pairwise
from statistics import median
from uuid import NAMESPACE_URL, uuid5

from house_survey_frontage import Row, gate_opening
from house_survey_geometry import coordinate, line
from shapely import get_parts, union_all
from shapely.geometry import LineString, Point, Polygon, mapping, shape

ROOF_SELECTION_TOLERANCE_M = 2


def uid(key):
    return uuid5(NAMESPACE_URL, "alamat/frontage-census/v1/" + key).hex


def xy(point, axis):
    return point.x * axis[0] + point.y * axis[1]


def sides(road, footprint):
    middle = footprint.representative_point()
    station = road.project(middle)
    a = road.interpolate(max(0, station - 3))
    b = road.interpolate(min(road.length, station + 3))
    length = a.distance(b)
    if length < 0.1:
        raise ValueError("Road has no direction")
    normal = (a.y - b.y) / length, (b.x - a.x) / length
    if xy(middle, normal) < xy(road.interpolate(station), normal):
        normal = -normal[0], -normal[1]
    return normal


@dataclass
class Strip:
    poly: object
    road: object
    normal: tuple

    def same_side(self, other):
        if (
            sum(a * b for a, b in zip(self.normal, other.normal)) < 0.91
            or self.poly.distance(other.poly) > 2.5
        ):
            return False
        # Fronting separate parallel streets can share a rear wall.
        a, b = self.poly.representative_point(), other.poly.representative_point()
        return (
            self.road.distance(other.road) <= 6
            and xy(a, other.normal)
            > xy(other.road.interpolate(other.road.project(a)), other.normal)
            and xy(b, self.normal)
            > xy(self.road.interpolate(self.road.project(b)), self.normal)
        )


@dataclass
class Segment(Row):
    owner_left: float
    owner_right: float
    last: bool
    street_shift: float = 0.0

    def register(self, views):
        """Fit the cross-street offset between the satellite road and the pano track."""
        stations = {
            v["pose"]["pano"]: self.geo.local_point(v["pose"]["point"]) for v in views
        }
        offsets = []
        for camera in stations.values():
            t = self.road.project(camera)
            point = self.road.interpolate(t)
            if point.distance(camera) <= 16 and 0.2 < t < self.road.length - 0.2:
                offsets.append(xy(point, self.n) - xy(camera, self.n))
        if offsets:
            center = median(offsets)
            inliers = [v for v in offsets if abs(v - center) < 3.5]
            if len(inliers) >= 2 and len(inliers) >= 0.6 * len(offsets):
                self.street_shift = median(inliers)

    def owns(self, along):
        return self.owner_left <= along and (
            along < self.owner_right or self.last and along <= self.owner_right
        )

    def key(self):
        return uid(super().key() + f"/{self.owner_left:.2f}/{self.owner_right:.2f}")

    def core(self):
        return self.scope.intersection(
            axis_box(self, self.owner_left, self.owner_right)
        )


def axis_box(row, left, right):
    return Polygon(
        [
            row.point(left, row.front - 1),
            row.point(right, row.front - 1),
            row.point(right, row.back + 1),
            row.point(left, row.back + 1),
        ]
    )


def segments(geo, proposals):
    """Use full property envelopes for evidence. Only the roof point decides green-frame membership."""
    area = geo.local(geo.area)
    strips = []
    for item in sorted(proposals, key=lambda h: not h.get("censusRow")):
        if (
            not item.get("road")
            or not item.get("geometry")
            or item.get("issue") == "satellite_gap"
        ):
            continue
        try:
            poly, road = geo.polygon(item), geo.local(line(item["road"]))
            if (
                poly.geom_type != "Polygon"
                or not poly.is_valid
                or not poly.intersects(area)
                or poly.area < 12
            ):
                continue
            strip = Strip(poly, road, sides(road, poly))
            if not item.get("censusRow") and any(
                prior.same_side(strip)
                and poly.intersection(prior.poly).area > 0.65 * poly.area
                for prior in strips
            ):
                continue
            strips.append(strip)
        except (ValueError, KeyError, TypeError):
            continue
    pending = set(range(len(strips)))
    result = []
    while pending:
        seed = min(pending)
        group, work = [], [seed]
        pending.remove(seed)
        while work:
            i = work.pop()
            current = strips[i]
            group.append(current)
            # Avoid turning through an entire street corner by transitive grouping.
            nearby = [
                j
                for j in sorted(pending)
                if current.same_side(strips[j])
                and sum(a * b for a, b in zip(strips[seed].normal, strips[j].normal))
                > 0.87
            ]
            pending.difference_update(nearby)
            work.extend(nearby)
        normal = tuple(median(s.normal[i] for s in group) for i in (0, 1))
        length = math.hypot(*normal)
        n = normal[0] / length, normal[1] / length
        u = n[1], -n[0]
        union = union_all([s.poly for s in group])
        if union.geom_type != "Polygon":
            union = union.buffer(0.8, join_style="mitre").buffer(
                -0.8, join_style="mitre"
            )
        for poly in get_parts(union):
            if poly.geom_type != "Polygon" or not poly.intersects(area):
                continue
            coords = [Point(p) for p in poly.exterior.coords]
            left, right = min(xy(p, u) for p in coords), max(xy(p, u) for p in coords)
            front, back = min(xy(p, n) for p in coords), max(xy(p, n) for p in coords)
            if right - left < 2.4 or back - front < 3:
                continue
            count = math.ceil((right - left) / 38)
            for i in range(count):
                lo = left + (right - left) * i / count
                hi = left + (right - left) * (i + 1) / count
                mid = Point(
                    u[0] * (lo + hi) / 2 + n[0] * front,
                    u[1] * (lo + hi) / 2 + n[1] * front,
                )
                street = min(group, key=lambda s: s.road.distance(mid)).road
                row = Segment(
                    geo,
                    poly,
                    street,
                    [],
                    u,
                    n,
                    max(left, lo - 9),
                    min(right, hi + 9),
                    front,
                    back,
                    lo,
                    hi,
                    i == count - 1,
                )
                row.scope = poly.intersection(axis_box(row, row.left, row.right))
                if row.core().intersection(area).area < 2:
                    continue
                local = [
                    Point(p)
                    for part in get_parts(row.scope)
                    if part.geom_type == "Polygon"
                    for p in part.exterior.coords
                ]
                row.front, row.back = (
                    min(xy(p, n) for p in local),
                    max(xy(p, n) for p in local),
                )
                result.append(row)
    return sorted(result, key=lambda row: row.key())


def cut_trace(points, row):
    """Return (depth fraction, position along street) from gate end to rear end."""
    if (
        not points
        or len(points) < 2
        or any(len(p) != 2 or not all(0 <= x <= 1000 for x in p) for p in points)
    ):
        return None
    trace = sorted(
        [
            (1 - y / 1000, row.left + (row.right - row.left) * x / 1000)
            for x, y in points
        ]
    )
    if trace[0][0] > 0.35 or trace[-1][0] < 0.65:
        return None
    return [
        (0, trace[0][1]),
        *[(d, s) for d, s in trace if 0 < d < 1],
        (1, trace[-1][1]),
    ]


def at_depth(trace, depth):
    for (d0, s0), (d1, s1) in pairwise(trace):
        if depth <= d1 and d1 > d0:
            return s0 + (s1 - s0) * (depth - d0) / (d1 - d0)
    return trace[-1][1]


def shared_trace(row, left, right):
    """Snap two independent descriptions of one divider; keep bends when both see them."""
    lower, upper = left["opening"][1], right["opening"][0]
    available = [x for x in (left["right"], right["left"]) if x]
    # Hold the same dividing wall between both pairs of posts until it has
    # passed both entrances. A roof seam may bend before a recessed gate.
    gate_depth = max(left["opening"][2], right["opening"][2])
    through_posts = max(0.0, min(1.0, (gate_depth - row.front) / (row.back - row.front)))
    depths = sorted({0.0, through_posts, 1.0, *(d for trace in available for d, _ in trace)})
    line = [
        (
            d,
            median(at_depth(trace, d) for trace in available)
            if available
            else (lower + upper) / 2,
        )
        for d in depths
    ]
    constrained = [(d, (min(upper, max(lower, x)) if lower <= upper else (lower + upper) / 2)
                    if d <= through_posts else x) for d, x in line]
    known = bool(available) and all(abs(x - old) < 3 for (_, x), (_, old) in zip(constrained, line))
    if len(available) == 2 and abs(available[0][-1][1] - available[1][-1][1]) > 3:
        known = False
    return constrained, known


def uncertain_paths(row, poly, front, left, right, left_seen, right_seen, rear_seen):
    def divider(trace):
        return LineString(
            [row.point(s, front + d * (row.back - front)) for d, s in trace]
        )

    guides = [
        divider(left),
        divider(right),
        LineString(
            [row.point(left[-1][1], row.back), row.point(right[-1][1] + 0.01, row.back)]
        ),
        LineString(
            [row.point(left[0][1], front), row.point(right[0][1] + 0.01, front)]
        ),
    ]
    seen = [left_seen, right_seen, rear_seen, True]
    edges = []
    vertices = list(poly.exterior.coords)
    for a, b in pairwise(vertices):
        edge = LineString([a, b])
        mid = edge.interpolate(0.5, normalized=True)
        index = min(range(4), key=lambda i: guides[i].distance(mid))
        if not seen[index]:
            edges.append(list(row.geo.geographic(edge).coords))
    return edges


def duplicate_opening(first, second):
    left, right, depth, _ = first
    lo, hi, other_depth, _ = second
    overlap = min(right, hi) - max(left, lo)
    return (
        abs(depth - other_depth) < 2.3
        and overlap > 0.5 * min(right - left, hi - lo)
        and abs((left + right) - (lo + hi)) < 4.6
    )


def extend_trace(trace, fraction):
    if not fraction:
        return trace
    extended = [(fraction + d * (1 - fraction), s) for d, s in trace]
    return [(0, trace[0][1]), *extended]


def solve_segment(row, result, views):
    row.register(views)
    located = []
    failures = 0
    for home in result.get("homes", []):
        try:
            opening = measured_opening(row, home, views)
            lo, hi, depth, evidence = opening
            depth += row.street_shift
            opening = (lo, hi, depth, evidence)
            center = (lo + hi) / 2
            if (
                not row.left - 2 <= center <= row.right + 2
                or not row.front - 7 <= depth <= row.back
            ):
                raise ValueError
            located.append(
                {
                    "home": home,
                    "opening": opening,
                    "center": center,
                    "left": cut_trace(home.get("leftDivider"), row),
                    "right": cut_trace(home.get("rightDivider"), row),
                }
            )
        except (ValueError, TypeError, KeyError, IndexError):
            failures += 1
    located.sort(key=lambda g: g["center"])
    gates = []
    for gate in located:
        if gates and duplicate_opening(gates[-1]["opening"], gate["opening"]):
            # Adjacent narrow gates may share a post, but do not overlap.
            failures += 1
            if len(gate["opening"][3]) > len(gates[-1]["opening"][3]):
                gates[-1] = gate
        else:
            gates.append(gate)
    for a, b in pairwise(gates):
        if b["center"] - a["center"] <= 17 and a["opening"][1] <= b["opening"][0] + 1.5:
            # An alley or missing gate can separate two observations. Their own
            # visible dividers take precedence when they clearly describe different edges.
            if a["right"] and b["left"] and b["left"][0][1] - a["right"][0][1] > 3:
                continue
            trace, seen = shared_trace(row, a, b)
            a["right"], b["left"] = trace, trace
            a["rightSeen"] = b["leftSeen"] = seen
    homes, overlap_homes = [], []
    for gate in gates:
        lo, hi, depth, evidence = gate["opening"]
        middle = gate["center"]
        owned = row.owns(middle)
        if not owned and not row.left + 1 <= middle <= row.right - 1:
            continue
        left, right = gate["left"], gate["right"]
        seen = (gate.get("leftSeen", bool(left)), gate.get("rightSeen", bool(right)))
        # Localize the target gate even when a concealed party wall needs an approximate side.
        if left is None:
            bound = min(lo, max(row.left, lo - 1))
            left = [(0, bound), (1, bound)]
        if right is None:
            bound = max(hi, min(row.right, hi + 1))
            right = [(0, bound), (1, bound)]
        # Extend toward the gate while retaining every divider vertex in satellite space.
        front = max(row.front - 7, min(depth, row.front))
        extension = (row.front - front) / (row.back - front)
        left, right = extend_trace(left, extension), extend_trace(right, extension)
        # Street posts locate the entrance. A roof-side guess may cut through
        # that entrance; keep the gate and mark that dividing line as uncertain.
        if left[0][1] > lo + 0.25:
            left = [(0, lo), *left[1:]]
            seen = False, seen[1]
        if right[0][1] < hi - 0.25:
            right = [(0, hi), *right[1:]]
            seen = seen[0], False
        # A recessed gate can sit beyond the first bend in a wall. Constrain
        # that section at the measured posts as well as the street-side edge.
        station = (depth - front) / (row.back - front)
        if 0 < station <= 1:
            if at_depth(left, station) > lo + 0.25:
                left = sorted(
                    [(d, x) for d, x in left if d != station] + [(station, lo)]
                )
                seen = False, seen[1]
            if at_depth(right, station) < hi - 0.25:
                right = sorted(
                    [(d, x) for d, x in right if d != station] + [(station, hi)]
                )
                seen = seen[0], False

        def path(trace, front=front):
            return [row.point(s, front + d * (row.back - front)) for d, s in trace]

        cell = Polygon([*path(left), *reversed(path(right))])
        if not cell.is_valid or cell.is_empty:
            left, right = [(0, lo), (1, lo)], [(0, hi), (1, hi)]
            seen = False, False
            cell = Polygon([*path(left), *reversed(path(right))])
        opening = LineString([row.point(lo, depth), row.point(hi, depth)])
        yard = row.scope.intersection(cell)
        if (
            not yard.is_empty
            and opening.distance(yard) <= 7
            and not yard.buffer(0.35).covers(opening)
        ):
            # Extend just the entrance apron to its measured posts, never the entire row.
            apron = Polygon(
                [
                    row.point(lo, depth - 0.1),
                    row.point(hi, depth - 0.1),
                    row.point(hi, max(row.front, depth) + 2),
                    row.point(lo, max(row.front, depth) + 2),
                ]
            )
            yard = yard.union(apron.intersection(cell))
        parts = [
            p
            for p in get_parts(yard)
            if p.geom_type == "Polygon" and p.buffer(1.5).covers(opening)
        ]
        source = gate["home"]
        rear_visible = bool(source.get("rearVisible"))
        entrance_corridor = False
        roof = source.get("roofPoint")
        roof_point = None
        if roof and len(roof) == 2 and all(0 <= p <= 1000 for p in roof):
            roof_point = row.point(
                row.left + (row.right - row.left) * roof[0] / 1000,
                row.back - (row.back - row.front) * roof[1] / 1000,
            )
        if not parts and roof_point is not None and row.scope.covers(roof_point):
            # For a set-back house, a roof strip may stop several metres short
            # of the gate. Connect just the witnessed opening to its own roof.
            along, inward = row.axis(roof_point)
            if lo - 1 <= along <= hi + 1 and 2.5 <= inward - depth <= 28:
                offset = along - middle
                rear = min(row.back, inward + 2)
                parts = [
                    Polygon(
                        [
                            row.point(lo, depth),
                            row.point(hi, depth),
                            row.point(hi + offset, rear),
                            row.point(lo + offset, rear),
                        ]
                    )
                ]
                left, right = [(0, lo), (1, lo + offset)], [(0, hi), (1, hi + offset)]
                seen, rear_visible = (False, False), False
                entrance_corridor = True
        if not parts:
            failures += 1
            continue
        footprint = max(parts, key=lambda p: p.area)
        anchor = footprint.representative_point()
        if roof_point is not None and footprint.covers(roof_point):
            anchor = roof_point
        geographic_anchor = row.geo.geographic(anchor)
        # A roof on the resolved parcel determines green-frame membership.
        # For an off-parcel roof, tolerate at most two metres of drafting
        # error at both boundaries when the measured gate and anchor are in frame.
        map_gate = row.point(middle, depth)
        geographic_gate = row.geo.geographic(map_gate)
        if roof_point is not None and not row.geo.area.covers(row.geo.geographic(roof_point)):
            area = row.geo.local(row.geo.area)
            if (
                footprint.covers(roof_point)
                or footprint.distance(roof_point) > ROOF_SELECTION_TOLERANCE_M
                or area.distance(roof_point) > ROOF_SELECTION_TOLERANCE_M
                or not row.geo.area.covers(geographic_gate)
                or not row.geo.area.covers(geographic_anchor)
            ):
                continue
        if not row.geo.area.covers(geographic_anchor):
            inside = footprint.intersection(row.geo.local(row.geo.area))
            if inside.is_empty or inside.area == 0:
                failures += 1
                continue
            geographic_anchor = row.geo.geographic(inside.representative_point())
        point = coordinate(
            row.geo.geographic(row.point(middle, depth - row.street_shift))
        )
        key = uid(f"{point['lng']:.6f}/{point['lat']:.6f}")
        unknown = uncertain_paths(row, footprint, front, left, right, *seen, rear_visible)
        if entrance_corridor:
            unknown = [
                list(row.geo.geographic(edge).coords)
                for a, b in pairwise(footprint.exterior.coords)
                if not (edge := LineString([a, b])).equals(opening)
            ]
        home = {
            "id": key,
            "geometry": mapping(row.geo.geographic(footprint)),
            "anchor": coordinate(geographic_anchor),
            "road": list(row.geo.geographic(row.road).coords),
            "frontage": list(row.geo.geographic(opening).coords),
            "facade": None,
            "issue": None,
            "gateBoundary": {
                "method": "street_frontage_census_v1",
                "point": point,
                "cue": source["gateCue"],
                "divider": source.get("dividerCue", ""),
                "views": evidence,
                "uncertainEdges": unknown,
                "mapPoint": coordinate(geographic_gate),
                "mapShift": [round(row.street_shift * c, 3) for c in row.n],
                "status": "partial" if unknown else "verified",
            },
        }
        try:
            row.geo.target(home)
        except ValueError:
            failures += 1
            continue
        (homes if owned else overlap_homes).append(home)
    return {
        "houses": homes,
        "overlapHouses": overlap_homes,
        "complete": bool(homes and result.get("complete")) and not failures,
        "reason": result.get("reason", "")
        or ("Some entrances or boundaries could not be located" if failures else ""),
        "unlocated": failures,
    }


def uncovered_frontages(row, result):
    """Find interior breaks in a residential row that can be checked against its captured views."""
    homes = [*result["houses"], *result.get("overlapHouses", [])]
    if len(homes) < 2:
        return []
    axis = row.front + 0.5 * (row.back - row.front)
    cross_section = LineString(
        [row.point(row.owner_left, axis), row.point(row.owner_right, axis)]
    )
    territory = row.scope.intersection(row.geo.local(row.geo.area))
    mapped = union_all([row.geo.polygon(h) for h in homes])
    stations = [
        row.axis(row.geo.local_point(h["gateBoundary"]["mapPoint"]))[0] for h in homes
    ]
    ranges = []
    for gap in get_parts(cross_section.intersection(territory).difference(mapped)):
        if gap.geom_type != "LineString" or gap.length < 3.2:
            continue
        center = row.axis(gap.interpolate(0.5, normalized=True))[0]
        if not min(stations) < center < max(stations):
            continue
        first, last = sorted(
            row.axis(Point(p))[0] for p in (gap.coords[0], gap.coords[-1])
        )
        spans = [
            round(1000 * (x - row.left) / (row.right - row.left)) for x in (first, last)
        ]
        ranges.append((gap.length, spans))
    return [span for _, span in sorted(ranges, reverse=True)[:2]]


def add_frontage_observations(initial, extra, ranges):
    """Only a positively seen entrance whose roof falls in the queried gap is eligible."""
    observations = []
    for home in extra.get("homes", []):
        anchor = home.get("roofPoint")
        if (
            anchor
            and len(anchor) == 2
            and any(lo - 15 <= anchor[0] <= hi + 15 for lo, hi in ranges)
        ):
            observations.append(home)
    return {
        **initial,
        "homes": [*initial["homes"], *observations],
        "reviewedRanges": ranges,
        "reviewReason": extra.get("reason", ""),
    }


def measured_opening(row, home, views):
    """A crop and its wide view are one station. Salvage good rays independently."""
    unique = {}
    for obs in home["views"]:
        try:
            index = obs["view"]
            if not 1 <= index <= len(views):
                continue
            measured = gate_opening(row, {"views": [obs]}, views)
            pose = views[index - 1]["pose"]
            center_error = abs((obs["leftPost"][0] + obs["rightPost"][0]) / 2 - 500)
            old = unique.get(pose["pano"])
            if old is None or center_error < old[0]:
                unique[pose["pano"]] = (center_error, obs, measured)
        except (ValueError, KeyError, IndexError, TypeError):
            continue
    if not unique:
        raise ValueError("No usable gatepost pair")
    ranked = sorted(unique.values(), key=lambda item: item[0])
    if len(ranked) > 1:
        centers = [(r[2][0] + r[2][1]) / 2 for r in ranked]
        if max(centers) - min(centers) > 4.5:
            raise ValueError("Gate projections disagree")
        try:
            return gate_opening(row, {"views": [r[1] for r in ranked]}, views)
        except ValueError:
            pass
    return ranked[0][2]


def same_gate_image(a, b):
    """Compare gateposts in identical frames, preserving adjacent gates sharing just one post."""
    for first in a["gateBoundary"]["views"]:
        for second in b["gateBoundary"]["views"]:
            if first["sha256"] != second["sha256"]:
                continue
            a0, a1 = first["leftPost"][0], first["rightPost"][0]
            b0, b1 = second["leftPost"][0], second["rightPost"][0]
            if min(a1, b1) - max(a0, b0) >= 0.7 * (max(a1, b1) - min(a0, b0)):
                return True
    return False


def retained_frontage(poly, front, anchor):
    """Keep the measured center when another roof outline overlaps one end of a gate."""
    if poly.buffer(1.5).covers(front):
        return front
    if not poly.covers(anchor):
        return None
    middle = front.length / 2
    for piece in get_parts(poly.intersection(front)):
        if piece.geom_type != "LineString" or piece.length < 2 * front.length / 3:
            continue
        start, end = sorted(
            front.project(Point(pt)) for pt in (piece.coords[0], piece.coords[-1])
        )
        radius = min(middle - start, end - middle)
        if radius >= 0.9:
            return LineString(
                [front.interpolate(middle - radius), front.interpolate(middle + radius)]
            )
    return None


def reviewed_plan(geo, start, prior, stages):
    """Keep evidence-backed targets independently and expose only uncovered portions as gaps."""
    homes, old_gaps, obstacles = prior
    accepted, polygons, gates = [], [], []

    def quality(h):
        return (
            bool(h["gateBoundary"]["uncertainEdges"]),
            -len(h["gateBoundary"]["views"]),
            h["id"],
        )

    ordered = sorted(
        (h for _, result in stages for h in result["houses"]),
        key=quality,
    )
    # An adjacent camera window can see a gate hidden in its owning window.
    # Reconcile overlap witnesses after the primary observations, before finding gaps.
    ordered.extend(
        sorted((h for _, r in stages for h in r.get("overlapHouses", [])), key=quality)
    )
    conflicts = []
    for home in ordered:
        poly = geo.polygon(home)
        gate = geo.local_point(home["gateBoundary"]["point"])
        if any(
            home["id"] == other["id"]
            or gate.distance(p) < 4
            and (
                (
                    gate.distance(p) <= 2
                    and poly.intersection(q).area > 0.25 * min(poly.area, q.area)
                )
                or same_gate_image(home, other)
            )
            for p, q, other in zip(gates, polygons, accepted)
        ):
            continue
        overlaps = [q for q in polygons if poly.intersection(q).area > 0.015]
        if overlaps:
            occupied = union_all(overlaps)
            remainder = poly.difference(occupied)
            front = geo.local(line(home["frontage"]))
            anchor = geo.local_point(home["anchor"])
            parts = [
                (p, usable)
                for p in get_parts(remainder)
                if p.geom_type == "Polygon"
                and p.area >= 8
                and (usable := retained_frontage(p, front, anchor)) is not None
            ]
            if not parts:
                conflicts.append(
                    {
                        "id": uid(home["id"] + "/conflict"),
                        "geometry": home["geometry"],
                        "road": home["road"],
                        "issue": "uncertain_outline",
                    }
                )
                continue
            poly, usable = max(parts, key=lambda part: part[0].area)
            altered = poly.boundary.intersection(occupied.boundary)
            uncertain = [
                *home["gateBoundary"]["uncertainEdges"],
                *[
                    list(geo.geographic(edge).coords)
                    for edge in get_parts(altered)
                    if edge.geom_type == "LineString"
                ],
            ]
            home = {
                **home,
                "frontage": list(geo.geographic(usable).coords)
                if usable is not front
                else home["frontage"],
                "geometry": mapping(geo.geographic(poly)),
                "gateBoundary": {
                    **home["gateBoundary"],
                    **(
                        {"measuredFrontage": home["frontage"]}
                        if usable is not front
                        else {}
                    ),
                    "uncertainEdges": uncertain,
                    "status": "partial",
                },
            }
            if not poly.covers(geo.local_point(home["anchor"])):
                inside = poly.intersection(geo.local(geo.area))
                if inside.is_empty or inside.area < 1:
                    continue
                home["anchor"] = coordinate(
                    geo.geographic(inside.representative_point())
                )
            try:
                geo.target(home)
            except ValueError:
                conflicts.append(
                    {
                        "id": uid(home["id"] + "/edge"),
                        "geometry": home["geometry"],
                        "issue": "uncertain_outline",
                    }
                )
                continue
        gates.append(gate)
        polygons.append(poly)
        accepted.append(home)
    covered = union_all(polygons)
    gaps = []
    area = geo.local(geo.area)

    def add_gap(item, territory):
        evidence = {k: v for k, v in item.items() if k not in ("id", "geometry")}
        signature = json.dumps(evidence, sort_keys=True, separators=(",", ":"))
        remaining = territory.intersection(area).difference(covered)
        for part in get_parts(remaining):
            if (
                part.geom_type == "Polygon"
                and part.area >= 14
                and not part.buffer(-1).is_empty
            ):
                gaps.append((part, evidence, signature))

    checked = union_all([row.core() for row, _ in stages])
    for home in homes:
        # Segment results own the checked part. A satellite-only candidate
        # beyond that territory still needs independent entrance evidence.
        add_gap(
            {
                **home,
                "issue": "uncertain_outline",
                "reason": "The satellite candidate has no evidence of a separate entrance",
            },
            geo.polygon(home).difference(checked),
        )
    for item in [*old_gaps, *conflicts]:
        add_gap(
            item,
            geo.polygon(item).difference(checked)
            if item in old_gaps
            else geo.polygon(item),
        )
    for row, result in stages:
        remaining = row.core().difference(covered)
        if not result["complete"] or not remaining.buffer(-2.3).is_empty:
            add_gap(
                {
                    "id": row.key(),
                    "issue": "uncertain_outline",
                    "road": list(geo.geographic(row.road).coords),
                    "reason": result.get("reason")
                    or "Some entrances or boundaries on this segment still need verification",
                },
                remaining,
            )
    # A smaller patch with identical evidence contributes no new coverage
    # if a larger patch covers it fully. Keep overlaps with distinct evidence.
    kept = set()
    coverage = {}
    for index in sorted(range(len(gaps)), key=lambda i: -gaps[i][0].area):
        part, _, signature = gaps[index]
        matching = coverage.setdefault(signature, [])
        if not any(other.covers(part) for other in matching):
            matching.append(part)
            kept.add(index)
    gap_ids = set()
    review_gaps = []
    for index, (part, evidence, signature) in enumerate(gaps):
        if index not in kept:
            continue
        key = "gap/" + part.normalize().wkb_hex
        identity = uid(key)
        if identity in gap_ids:
            identity = uid(key + "/" + signature)
        gap_ids.add(identity)
        review_gaps.append({
            **evidence,
            "geometry": mapping(geo.geographic(part)),
            "id": identity,
        })
    # Resolved rows no longer block their own frontage camera during capture.
    obstacles = [
        o for o in obstacles if geo.local(shape(o)).intersection(checked).area < 1
    ]
    return (
        geo.order(accepted, start),
        review_gaps,
        [*obstacles, *[gap["geometry"] for gap in review_gaps]],
    )
