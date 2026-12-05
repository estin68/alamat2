"""Choose one likely frontage road for a narrow selection of row houses."""
import math
from collections import defaultdict
from itertools import pairwise

METERS_PER_DEGREE = 111_320
SEARCH_RADIUS = 35
FRONTAGE_TYPES = {"residential", "living_street", "unclassified", "tertiary", "road"}


def search_bounds(polygon):
    from alephgeo.geo import extent

    south, west, north, east = extent(polygon)
    lat_padding = SEARCH_RADIUS / METERS_PER_DEGREE
    lon_padding = lat_padding / max(.01, math.cos(math.radians((south + north) / 2)))
    return (max(-90, south - lat_padding), max(-180, west - lon_padding),
            min(90, north + lat_padding), min(180, east + lon_padding))


def runs_along_row(dx, dy, minimum_alignment=.85):
    return dx != 0 and abs(dx) >= minimum_alignment * math.hypot(dx, dy)


def parallel_span(points, bounds, name, *, allowed_uncovered=None):
    """Score the portions of a road that run alongside the row, in meters."""
    left, near, right, far = bounds
    spans = []
    for (a, ay), (b, by) in pairwise(points):
        dx = abs(b - a)
        if not runs_along_row(dx, by - ay) or (allowed_uncovered is None and dx < 1):
            continue
        start, end = max(left, min(a, b)), min(right, max(a, b))
        if end <= start:
            continue
        start_y = ay + (by - ay) * (start - a) / (b - a)
        end_y = ay + (by - ay) * (end - a) / (b - a)
        center_y = (start_y + end_y) / 2
        gap = max(near - center_y, center_y - far, 0)
        if gap <= 30:
            spans.append((start, end, start_y, end_y, gap))
    covered = 0
    edge = left
    for start, end, *_ in sorted(spans):
        covered += max(0, end - max(start, edge))
        edge = max(edge, end)
    length = right - left
    required = .55 * length if allowed_uncovered is None else length - allowed_uncovered
    if not spans or covered < required:
        return None
    y_values = [value for _, _, a, b, _ in spans for value in (a, b)]
    if max(y_values) - min(y_values) > 22:
        return None
    segment_length = sum(end - start for start, end, *_ in spans)
    separation = sum((end - start) * gap for start, end, _, _, gap in spans) / segment_length
    score = separation + 15 * (1 - min(covered / length, 1)) + (0 if name else 5)
    return score, (min(span[0] for span in spans), min(y_values), max(span[1] for span in spans), max(y_values))


def road_reference(points, bounds):
    from alephgeo.geo import distance

    if not isinstance(points, list) or not 2 <= len(points) <= 1000:
        return None
    south, west, north, east = bounds
    for point in points:
        if (not isinstance(point, list) or len(point) != 2 or any(type(value) not in (int, float) for value in point)
                or not (west <= point[0] <= east and south <= point[1] <= north)):
            return None
    path = [tuple(reversed(point)) for point in points]
    return path if 4 <= sum(distance(a, b) for a, b in pairwise(path)) <= 450 else None


def frontage_chains(ways, depth, bounds, follows_frontage, *, join_unnamed=False):
    from alephgeo.geo import clip, corners
    from alephgeo.routes import chains
    from alephgeo.streetview import roads

    eligible = [way for way in ways if way["tags"].get("highway") in FRONTAGE_TYPES
                and way["tags"].get("access") != "private"
                and way["tags"].get("bridge") != "yes"
                and way["tags"].get("tunnel") != "yes"]
    local_ids = {part["osm_id"] for part in roads(eligible, corners(bounds), depth)}
    groups = defaultdict(list)
    names_by_way = {}
    for way in eligible:
        if way["id"] not in local_ids:
            continue
        name = way["tags"].get("name", "")
        layer = str(way["tags"].get("layer", "0"))
        names_by_way[way["id"]] = name
        group_name = None if join_unnamed else name
        # Exclude crossing spurs before forming chains so they cannot break a frontage at a junction.
        for (a, a_node), (b, b_node) in pairwise(zip(way["points"], way["nodes"], strict=True)):
            local = clip(a, b, bounds)
            if local and follows_frontage(*local):
                groups[(group_name, layer)].append(dict(id=way["id"], points=[tuple(a), tuple(b)],
                                                        nodes=[a_node, b_node]))
    for (name, layer), group in groups.items():
        for chain in chains(group):
            label = name
            if name is None:
                names = {names_by_way[identity] for identity in chain["way_ids"]}
                if len(names) != 2 or "" not in names:
                    continue
                label = (names - {""}).pop()
            yield dict(chain, name=label, layer=layer)


def section_along_reference(line, reference_samples, reference_length):
    from alephgeo.geo import RoadIndex

    index = RoadIndex([line], radius=8)
    positions, distances = [], []
    for sample in reference_samples:
        segments = index.near(sample).get(0)
        if not segments:
            return None
        along, gap = line.project(sample, segments)
        if gap > 8:
            return None
        positions.append(along)
        distances.append(gap)
    if positions[0] > positions[-1]:
        positions.reverse()
    start, end = positions[0], positions[-1]
    if end - start < .75 * reference_length or any(a - b > 1 for a, b in pairwise(positions)):
        return None
    return sum(distances) / len(distances), start, end


def row_sections(points, axis):
    """Keep opposite legs of a road that doubles back as separate candidates."""
    section = points[:1]
    direction = None
    for a, b in pairwise(points):
        forward = axis(b) > axis(a)
        if direction is not None and direction != forward:
            yield section
            section = [a]
        section.append(b)
        direction = forward
    yield section


def trim_edges(points, positions, start, end):
    """Clip a chain along its stations, retaining the original edge identity."""
    def interpolate(a, b, fraction):
        if fraction <= 0:
            return a
        if fraction >= 1:
            return b
        return tuple(x + (y - x) * fraction for x, y in zip(a, b, strict=True))

    edges = {}
    for (a, a_position), (b, b_position) in pairwise(zip(points, positions, strict=True)):
        delta = b_position - a_position
        if not delta or max(a_position, b_position) <= start or min(a_position, b_position) >= end:
            continue
        first, last = sorted(((start - a_position) / delta, (end - a_position) / delta))
        edges[a, b] = (interpolate(a, b, first), interpolate(a, b, last))
    return edges


def frontage_road(polygon, ways, depth, bounds, reference=None):
    from alephgeo.geo import Line, bearing, clamp

    target_road = road_reference(reference, bounds)
    if reference is not None and target_road is None:
        return None, "none"
    target = target_road or polygon
    if target_road:
        reference_line = Line(target_road)
        intervals = math.ceil(reference_line.length / 5)
        samples = [reference_line.at(reference_line.length * index / intervals) for index in range(intervals + 1)]
    lat = sum(point[0] for point in target) / len(target)
    lon = sum(point[1] for point in target) / len(target)
    lon_scale = math.cos(math.radians(lat)) * METERS_PER_DEGREE
    if lon_scale < 1:
        return None, "none"

    def meters(point):
        return (point[1] - lon) * lon_scale, (point[0] - lat) * METERS_PER_DEGREE

    local = [meters(point) for point in target]
    angle = .5 * math.atan2(2 * sum(x * y for x, y in local), sum(x * x - y * y for x, y in local))
    cos, sin = math.cos(angle), math.sin(angle)

    def aligned(point):
        x, y = meters(point)
        return cos * x + sin * y, -sin * x + cos * y

    def follows_frontage(a, b):
        if target_road:
            middle = tuple((u + v) / 2 for u, v in zip(a, b, strict=True))
            station, _ = reference_line.project(middle)
            return abs(math.cos(math.radians(bearing(a, b) - reference_line.heading(station, 20)))) >= .85
        ax, ay = aligned(a)
        bx, by = aligned(b)
        return runs_along_row(bx - ax, by - ay)

    def geographic(u, v):
        south, west, north, east = bounds
        return (clamp(lat + (sin * u + cos * v) / METERS_PER_DEGREE, south, north),
                clamp(lon + (cos * u - sin * v) / lon_scale, west, east))

    axis, across = zip(*(aligned(point) for point in target))
    left, right = min(axis), max(axis)
    near, far = min(across), max(across)
    length = right - left
    if not target_road:
        if length < 1.65 * (far - near):
            return None, "area"
        if length < 12 or length > 450:
            return None, "none"

    # Prefer a sustained parallel segment over an intersecting street or a short driveway.
    def matching_sections(join_unnamed=False):
        for part in frontage_chains(ways, depth, bounds, follows_frontage, join_unnamed=join_unnamed):
            if target_road:
                line = Line(part["points"])
                match = section_along_reference(line, samples, reference_line.length)
                if not match:
                    continue
                score, first, last = match
                trace = [line.at(first), *(point for point, station in zip(line.points, line.cumulative, strict=True)
                                           if first < station < last), line.at(last)]
                along, across = zip(*(aligned(point) for point in trace))
                span = min(along), min(across), max(along), max(across)
                edges = trim_edges(line.points, line.cumulative, first - 6, last + 6)
                yield score, part, span, edges
            else:
                for section in row_sections(part["points"], lambda point: aligned(point)[0]):
                    coordinates = list(map(aligned, section))
                    match = parallel_span(coordinates, (left, near, right, far), part["name"])
                    if match:
                        score, span = match
                        edges = trim_edges(section, [x for x, _ in coordinates], span[0] - 6, span[2] + 6)
                        yield score, part, span, edges

    candidates = list(matching_sections())
    if target_road:
        def original_edges(match):
            return {frozenset(edge) for edge in match[3]}

        for continuation in matching_sections(join_unnamed=True):
            layer = continuation[1]["layer"]
            edges = original_edges(continuation)
            # A partial match on this same chain is not a competing road.
            candidates = [candidate for candidate in candidates if candidate[1]["layer"] != layer
                          or not original_edges(candidate) <= edges]
            candidates.append(continuation)
    if not candidates:
        return None, "none"
    candidates.sort(key=lambda candidate: candidate[0])
    score, road, (start, low, end, high), edges = candidates[0]
    if len(candidates) > 1 and candidates[1][0] - score < 5:
        return None, "ambiguous"
    start, low, end, high = start - 6, low - 7, end + 6, high + 7
    corridor = [geographic(u, v) for u, v in ((start, low), (end, low), (end, high), (start, high))]
    points = [next(iter(edges.values()))[0], *(b for _, b in edges.values())]
    return dict(road, points=points, edges=edges, polygon=corridor), "matched"
