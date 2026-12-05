"""Locate visible building candidates along one side of a road."""
import math
from collections import defaultdict
from dataclasses import dataclass
from itertools import pairwise
from statistics import median

from shapely.affinity import rotate, scale, translate
from shapely.geometry import LineString, MultiPoint, Point, Polygon, box, mapping, shape
from shapely.ops import linemerge, nearest_points

from frontage import FRONTAGE_TYPES, METERS_PER_DEGREE, SEARCH_RADIUS, parallel_span, runs_along_row

# A wide outline or an uncovered span may contain several attached homes.
TERRACE_REVIEW_WIDTH = 11
MIN_TERRACE_WIDTH = 4
FRONTAGE_END_TOLERANCE = 2
MIN_ESTIMATED_END_WIDTH_RATIO = .75


@dataclass(frozen=True)
class RoofSpan:
    identity: str
    station: float
    width: float
    front: float
    rear: float


def road_bounds(area):
    west, south, east, north = area.bounds
    latitude_padding = SEARCH_RADIUS / METERS_PER_DEGREE
    longitude_padding = latitude_padding / max(.01, math.cos(math.radians(area.centroid.y)))
    return (max(-180, west - longitude_padding), max(-90, south - latitude_padding),
            min(180, east + longitude_padding), min(90, north + latitude_padding))


def parallel_road_runs(line, minimum_alignment):
    """Yield connected runs that progress along the row without turning back."""
    points = []
    direction = 0
    for start, end in pairwise(line.coords):
        dx, dy = end[0] - start[0], end[1] - start[1]
        if dx == 0 and dy == 0:
            continue
        parallel = runs_along_row(dx, dy, minimum_alignment)
        if points and (not parallel or dx * direction < 0):
            yield LineString(points)
            points = []
        if parallel:
            if not points:
                points = [start]
            points.append(end)
            direction = 1 if dx > 0 else -1
    if points:
        yield LineString(points)


def find_road(area, lines, occupied_span=None, *, minimum_alignment=.85):
    left, low, right, high = area.bounds
    length = right - left
    if length < 12 or length > 450 or length < 1.65 * (high - low):
        return None, {"status": "none"}
    coverage = (occupied_span[0], low, occupied_span[1], high) if occupied_span else area.bounds

    by_name = defaultdict(list)
    vicinity = area.buffer(SEARCH_RADIUS).envelope
    for name, line in lines:
        clipped = line.intersection(vicinity)
        # Remove cross streets before merging so an unnamed junction does not split the frontage.
        for fragment in getattr(clipped, "geoms", (clipped,)):
            if fragment.geom_type == "LineString":
                for run in parallel_road_runs(fragment, minimum_alignment):
                    by_name[name].append(run)

    ranked = []
    for name, fragments in by_name.items():
        merged = linemerge(fragments)
        paths = merged.geoms if merged.geom_type == "MultiLineString" else [merged]
        for line in paths:
            for run in parallel_road_runs(line, minimum_alignment):
                match = parallel_span(run.coords, coverage, name, allowed_uncovered=FRONTAGE_END_TOLERANCE)
                if match:
                    score, _ = match
                    ranked.append((score, name, run))

    if not ranked:
        return None, {"status": "none"}
    ranked.sort(key=lambda item: item[0])
    score, name, best = ranked[0]
    if len(ranked) > 1 and ranked[1][0] - score < 5:
        return None, {"status": "ambiguous"}
    if best.coords[0][0] > best.coords[-1][0]:
        best = best.reverse()
    return best, {"status": "matched", "name": name}


def row_bearing(geometry):
    enclosing = geometry.minimum_rotated_rectangle
    vertices = enclosing.exterior.coords if enclosing.geom_type == "Polygon" else enclosing.coords
    edges = ((b[0] - a[0], b[1] - a[1]) for a, b in pairwise(vertices))
    dx, dy = max(edges, key=lambda edge: math.hypot(*edge), default=(0, 0))
    if (dx if abs(dx) >= abs(dy) else dy) < 0:
        dx, dy = -dx, -dy
    return math.atan2(dy, dx)


def prepare_houses(row, footprints):
    prepared = []
    spans = []
    for identity, footprint in footprints:
        clipped = footprint.intersection(row)
        left, _, right, _ = footprint.bounds
        if right - left > TERRACE_REVIEW_WIDTH or clipped.geom_type != "Polygon" or clipped.is_empty:
            continue
        prepared.append((identity, clipped, clipped.representative_point()))
        spans.append((clipped.bounds[0], clipped.bounds[2]))

    covered_to = row.bounds[0]
    needs_count = len(prepared) < 2 or len(prepared) != len(footprints)
    for start, end in sorted(spans):
        needs_count |= start - covered_to > TERRACE_REVIEW_WIDTH
        covered_to = max(end, covered_to)
    needs_count |= row.bounds[2] - covered_to > TERRACE_REVIEW_WIDTH
    occupied_span = None if needs_count else (min(start for start, _ in spans), max(end for _, end in spans))
    return prepared, needs_count, occupied_span


def estimate_row_gaps(row, prepared, footprints, road):
    """Suggest divisions only between two mapped homes on the same frontage."""
    if road is None or len(prepared) < 2:
        return []
    (x1, y1), (x2, y2) = road.coords[0], road.coords[-1]
    bearing = math.atan2(y2 - y1, x2 - x1)

    def along_road(geometry):
        return rotate(geometry, -bearing, origin=(0, 0), use_radians=True)

    row = along_road(row)
    front_is_low = along_road(road.centroid).y < row.centroid.y
    bounds_by_id = {identity: along_road(footprint).bounds for identity, footprint in footprints}
    ordered = sorted((along_road(outline).bounds, identity) for identity, outline, _ in prepared)
    widths = {}
    for (clipped_left, _, clipped_right, _), identity in ordered:
        left, low, right, high = bounds_by_id[identity]
        if min(right - left, high - low) >= MIN_TERRACE_WIDTH and clipped_right - clipped_left >= .65 * (right - left):
            widths[identity] = right - left
    if len(widths) < 2:
        return []

    row_width = median(widths.values())
    estimates = []
    covered_to = ordered[0][0][0]
    for ((_, low, start, high), first_id), ((end, next_low, _, next_high), next_id) in pairwise(ordered):
        covered_to = max(covered_to, start)
        if start < covered_to or first_id not in widths or next_id not in widths:
            continue
        gap = end - start
        count = round(gap / row_width)
        if count < 1:
            continue
        step = gap / count
        if not MIN_TERRACE_WIDTH <= step <= TERRACE_REVIEW_WIDTH or abs(step - row_width) > .35 * row_width:
            continue
        if count > 3 and abs(widths[first_id] - widths[next_id]) > .3 * row_width:
            continue
        if min(high, next_high) - max(low, next_low) < 2:
            continue
        front, next_front = (low, next_low) if front_is_low else (high, next_high)
        if abs(front - next_front) > 5:
            continue

        # A partial roof footprint can understate the depth of an attached home.
        depth = max(high - low, next_high - next_low) * (1 if front_is_low else -1)
        edges = [(start + fraction * gap, front + fraction * (next_front - front))
                 for fraction in (index / count for index in range(count + 1))]
        for index, ((left, front_left), (right, front_right)) in enumerate(pairwise(edges)):
            division = Polygon([(left, front_left), (right, front_right),
                                (right, front_right + depth), (left, front_left + depth)])
            clipped = division.intersection(row)
            if clipped.geom_type == 'Polygon' and clipped.area >= .75 * division.area:
                outline = rotate(clipped, bearing, origin=(0, 0), use_radians=True)
                estimates.append((f"estimated:{first_id}:{next_id}:{count}:{index}", outline))
    return estimates


def estimate_full_row(row, footprints, prepared, road):
    """Fit terrace divisions without replacing distinct mapped homes."""
    if road is None or len(footprints) < 3:
        return None
    (x1, y1), (x2, y2) = road.coords[0], road.coords[-1]
    bearing = math.atan2(y2 - y1, x2 - x1)

    def along_road(geometry):
        return rotate(geometry, -bearing, origin=(0, 0), use_radians=True)

    row = along_road(row)
    left, bottom, right, top = row.bounds
    if right - left < 3 * (top - bottom):
        return None

    road_y = along_road(road.centroid).y
    side = 1 if road_y < row.centroid.y else -1
    spans = []
    for identity, outline in footprints:
        west, low, east, high = along_road(outline).bounds
        front, rear = sorted(((low - road_y) * side, (high - road_y) * side))
        width = east - west
        if MIN_TERRACE_WIDTH <= width <= TERRACE_REVIEW_WIDTH and rear - front >= 3 and -1 <= front <= SEARCH_RADIUS:
            spans.append(RoofSpan(identity, (west + east) / 2, width, front, rear))
    if len(spans) < 3:
        return None

    # Front and rear fragments can describe the same house. Measure pitch at the street side.
    nearest_front = min(span.front for span in spans)
    references = sorted((span for span in spans if span.front <= nearest_front + 4), key=lambda span: span.station)
    if len(references) < 3:
        return None
    width = median(span.width for span in references)
    gaps = [second.station - first.station for first, second in pairwise(references)]
    observed_spacing = [gap for gap in gaps if .8 * width <= gap <= 1.3 * width]
    if not observed_spacing:
        return None
    initial_spacing = median(observed_spacing)
    if max(gaps) < 4 * initial_spacing:
        return None

    first, last = references[0], references[-1]
    distance = last.station - first.station
    spacing = distance / round(distance / initial_spacing)
    if not MIN_TERRACE_WIDTH <= spacing <= TERRACE_REVIEW_WIDTH:
        return None
    if any(abs((reference.station - first.station) / spacing - round((reference.station - first.station) / spacing)) > .32
           for reference in references):
        return None

    # Use the mapped depth band and the drawn sides to constrain the outermost homes.
    front, rear = median(reference.front for reference in references), max(span.rear for span in spans)
    if not 6 <= rear - front <= 32:
        return None
    lower, upper = sorted((road_y + side * front, road_y + side * rear))
    middle = (lower + upper) / 2
    cross_section = row.intersection(LineString([(left, middle), (right, middle)]))
    if cross_section.geom_type != 'LineString' or cross_section.is_empty:
        return None
    start, end = cross_section.bounds[0], cross_section.bounds[2]
    if max(first.station - start, end - last.station) > 4 * spacing:
        return None
    first_cell = math.ceil((start - first.station) / spacing)
    last_cell = math.floor((end - first.station) / spacing)

    by_cell = defaultdict(list)
    for span in spans:
        by_cell[round((span.station - first.station) / spacing)].append(span)
    result = []
    edges = [first.station + (index - .5) * spacing for index in range(first_cell, last_cell + 2)]
    for index, (west, east) in enumerate(pairwise(edges), first_cell):
        division = box(west, lower, east, upper)
        clipped = division.intersection(row)
        members = sorted(by_cell[index], key=lambda span: (span.front, span.identity))
        if len(members) > 1:
            common_west = max(span.station - span.width / 2 for span in members)
            common_east = min(span.station + span.width / 2 for span in members)
            # Only front/rear pieces aligned along the road can share a fitted home.
            if (common_east - common_west < .5 * min(span.width for span in members)
                    or any(second.front < first.rear - 1 for first, second in pairwise(members))):
                return None
        existing = [span.identity for span in members]
        end_estimate = index in (first_cell, last_cell) and not existing
        if clipped.geom_type != 'Polygon' or clipped.area < .5 * division.area:
            if end_estimate:
                continue
            return None
        if end_estimate:
            # Measure width within the local depth where this end meets its neighbor.
            inner_edge = east if index == first_cell else west
            shared_side = clipped.intersection(LineString([(inner_edge, lower), (inner_edge, upper)]))
            if shared_side.geom_type != 'LineString' or shared_side.is_empty:
                continue
            _, side_lower, _, side_upper = shared_side.bounds
            inset = .15 * (side_upper - side_lower)
            if any(
                clipped.intersection(LineString([(west, y), (east, y)])).length < MIN_ESTIMATED_END_WIDTH_RATIO * spacing
                for y in (side_lower + inset, side_upper - inset)
            ):
                continue
        identity = existing[0] if existing else f"estimated-row:{first.identity}:{last.identity}:{index}"
        outline = rotate(clipped, bearing, origin=(0, 0), use_radians=True)
        result.append((identity, outline, existing))
    if not result:
        return None
    preserved_roofs = {
        span.identity for index, members in by_cell.items()
        if index < first_cell or index > last_cell
        for span in members
    }
    represented = {identity for _, _, sources in result for identity in sources}
    replaced_cells = set()
    for identity, roof, _ in prepared:
        if identity in represented or identity in preserved_roofs:
            continue
        # A narrow mapped roof may be a poor spacing reference and still be a house.
        cells = [index for index, (_, outline, _) in enumerate(result)
                 if roof.intersection(outline).area > 1e-6]
        if len(cells) > 1 or any(result[index][2] for index in cells):
            return None
        replaced_cells.update(cells)
        preserved_roofs.add(identity)
    return [cell for index, cell in enumerate(result) if index not in replaced_cells], preserved_roofs


def locate_houses(area, buildings, segments):
    origin = area.centroid
    longitude_scale = METERS_PER_DEGREE * max(.01, math.cos(math.radians(origin.y)))

    def meters(geometry):
        return scale(translate(geometry, -origin.x, -origin.y),
                     longitude_scale, METERS_PER_DEGREE, origin=(0, 0))

    local = meters(area)
    angle = row_bearing(local)

    def align(geometry):
        return rotate(geometry, -angle, origin=(0, 0), use_radians=True)

    def geographic(geometry):
        unrotated = rotate(geometry, angle, origin=(0, 0), use_radians=True)
        return translate(scale(unrotated, 1 / longitude_scale, 1 / METERS_PER_DEGREE, origin=(0, 0)),
                         origin.x, origin.y)

    def coordinates(point):
        position = geographic(point)
        return [position.x, position.y]

    row = align(local)
    footprints = []
    outlines = []
    partial_roofs = []
    ids = set()
    for index, feature in enumerate(buildings):
        outline = shape(feature["geometry"])
        if outline.geom_type not in ("Polygon", "MultiPolygon") or outline.is_empty or not outline.is_valid:
            continue
        identity = str(feature.get("id") or (feature.get("properties") or {}).get("id") or index)
        anchor = outline.representative_point()
        if not area.covers(anchor):
            if outline.intersection(area).area > 0:
                partial_roofs.append((identity, outline))
            continue
        if identity not in ids:
            ids.add(identity)
            footprints.append((identity, align(meters(outline))))
            outlines.append({"id": identity, "anchor": [anchor.x, anchor.y], "geometry": mapping(outline)})
        if len(footprints) > 300:
            raise ValueError("The area contains too many buildings. Select one row of homes.")

    prepared, needs_count, occupied_span = prepare_houses(row, footprints)
    lines = []
    for feature in segments:
        properties = feature.get("properties") or {}
        if properties.get("subtype") != "road" or properties.get("class") not in FRONTAGE_TYPES:
            continue
        line = shape(feature["geometry"])
        if line.geom_type == "LineString" and line.is_valid and not line.is_empty:
            name = (properties.get("names") or {}).get("primary", "")
            lines.append((name, align(meters(line))))
    road, frontage = find_road(row, lines, occupied_span)
    road_references = footprints
    if frontage["status"] == "none" and lines:
        # Use the roofs that still intersect the selection to find the road after a shallow resize.
        road_references = footprints + [
            (identity, align(meters(outline))) for identity, outline in partial_roofs if identity not in ids
        ]
    rectangle = area.equals(area.envelope)
    if len(road_references) >= 2 and lines and (rectangle or frontage["status"] == "none"):
        turn = row_bearing(MultiPoint([footprint.representative_point() for _, footprint in road_references]))
        # The empty corners of a rectangular drag should not favor an unrelated road.
        prefer_roofs = rectangle and len(road_references) >= 3 and abs(math.sin(turn)) > math.sin(math.radians(10))

        def along_roofs(geometry):
            return rotate(geometry, -turn, origin=(0, 0), use_radians=True)

        roof_row = along_roofs(row)
        clipped = [along_roofs(footprint).intersection(roof_row) for _, footprint in road_references]
        bounds = [piece.bounds for piece in clipped if piece.area > 0]
        if len(bounds) >= 2 and (prefer_roofs or frontage["status"] == "none"):
            left, low = min(value[0] for value in bounds), min(value[1] for value in bounds)
            right, high = max(value[2] for value in bounds), max(value[3] for value in bounds)
            middle = (low + high) / 2
            row_left, _, row_right, _ = roof_row.bounds
            cross_section = roof_row.intersection(LineString([(row_left, middle), (row_right, middle)]))
            span = right - left
            if cross_section.length and span >= max(.7 * cross_section.length, 1.65 * (high - low), 12):
                road, frontage = find_road(box(left, low, right, high),
                                           [(name, along_roofs(line)) for name, line in lines],
                                           minimum_alignment=.94 if prefer_roofs else .85)
                if road is not None or prefer_roofs:
                    angle += turn
                    row = roof_row
                    footprints = [(identity, along_roofs(footprint)) for identity, footprint in footprints]
                    prepared, needs_count, _ = prepare_houses(row, footprints)

    def frontage_entrance(footprint, center):
        road_point = road.interpolate(road.project(center))
        face, _ = nearest_points(footprint.boundary, road_point)
        return face, road_point

    entrances = {}
    if road is not None:
        frontage_footprints = []
        frontage_outlines = []
        for identity, outline in partial_roofs:
            if identity in ids or identity in entrances:
                continue
            aligned = align(meters(outline))
            center = aligned.representative_point()
            entrance = frontage_entrance(aligned, center)
            # Shrinking over the roof center can leave the actual door inside.
            if not row.covers(entrance[0]):
                continue
            clipped = aligned.intersection(row)
            if clipped.area <= 0:
                continue
            entrances[identity] = entrance
            frontage_footprints.append((identity, aligned))
            frontage_outlines.append({"id": identity, "anchor": coordinates(clipped.representative_point()),
                                      "geometry": mapping(outline)})

        # A road through the middle of two rows does not establish a single frontage.
        offsets = []
        for _, footprint in footprints + frontage_footprints:
            point = footprint.representative_point()
            offsets.append(point.y - road.interpolate(road.project(point)).y)
        if offsets and min(offsets) < -2 and max(offsets) > 2:
            road, frontage = None, {"status": "ambiguous"}
        else:
            frontage["path"] = [coordinates(Point(point)) for point in road.simplify(.25).coords]
            if frontage_footprints:
                footprints.extend(frontage_footprints)
                outlines.extend(frontage_outlines)
                if len(footprints) > 300:
                    raise ValueError("The area contains too many buildings. Select one row of homes.")
                prepared, needs_count, _ = prepare_houses(row, footprints)

    row_fit = estimate_full_row(row, footprints, prepared, road) if needs_count else None
    measured_roofs = dict(footprints)
    measured_outlines = {outline["id"]: outline for outline in outlines}
    roof_centers = {identity: roof.representative_point() for identity, roof in measured_roofs.items()}
    if row_fit:
        estimates, preserved_roofs = row_fit
        mapped = [home for home in prepared if home[0] in preserved_roofs]
        if len(mapped) + len(estimates) <= 300:
            prepared = mapped
            outlines = [outline for outline in outlines if outline["id"] in preserved_roofs]
        else:
            row_fit = None
    if not row_fit:
        estimates = [(identity, outline, []) for identity, outline in estimate_row_gaps(row, prepared, footprints, road)]
    if len(prepared) + len(estimates) > 300:
        estimates = []

    def candidate_for(identity, clipped, center, entrance=None):
        candidate = {"id": identity, "coordinates": coordinates(center)}
        roof_center = roof_centers.get(identity)
        if roof_center is not None:
            candidate["roofAnchor"] = coordinates(roof_center)
        if road is not None:
            face, road_point = entrance or frontage_entrance(clipped, center)
            candidate.update(coordinates=coordinates(face), roadPoint=coordinates(road_point))
            if roof_center is not None:
                candidate["roofRoadPoint"] = coordinates(road.interpolate(road.project(roof_center)))
        return candidate

    candidates = []
    for identity, clipped, center in prepared:
        entrance = None
        if road is not None:
            entrance = entrances.get(identity) or frontage_entrance(measured_roofs[identity], roof_centers[identity])
            if not row.covers(entrance[0]):
                continue
        candidates.append(candidate_for(identity, clipped, center, entrance))
    for identity, outline, source_ids in estimates:
        center = outline.representative_point()
        candidate = {**candidate_for(identity, outline, center), "estimated": True, "sourceIds": source_ids}
        if identity in source_ids and identity in measured_outlines:
            candidate["sourceRoof"] = measured_outlines[identity]
        candidates.append(candidate)
        outlines.append({"id": identity, "anchor": coordinates(center), "geometry": mapping(geographic(outline)),
                         "estimated": True, "sourceIds": source_ids})
    # An offset gate can be selected even when the roof center and automatic pin are both outside.
    seen_roofs = set(measured_roofs)
    for identity, outline in partial_roofs:
        if identity in seen_roofs:
            continue
        seen_roofs.add(identity)
        if len(seen_roofs) > 300:
            raise ValueError("The area contains too many buildings. Select one row of homes.")
        anchor = outline.representative_point()
        outlines.append({"id": identity, "anchor": [anchor.x, anchor.y], "geometry": mapping(outline),
                         "verificationOnly": True})
    return {"candidates": candidates, "footprints": outlines, "footprintCount": len(footprints),
            "needsCount": needs_count or bool(estimates), "estimatedRow": bool(row_fit),
            "frontage": frontage}
