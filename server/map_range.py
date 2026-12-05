"""Build a read-only map preview from surveyed roads, roofs and entrance evidence."""

from collections import defaultdict
from dataclasses import dataclass, replace
from functools import lru_cache
from itertools import pairwise
from threading import Lock

from shapely import STRtree, get_parts, set_precision, transform
from shapely.geometry import LineString, MultiLineString, Point, Polygon, mapping, shape
from shapely.ops import linemerge, nearest_points, substring, unary_union

from address_country import outside_malaysia
from address_locations import MIN_TERRACE_WIDTH, TERRACE_REVIEW_WIDTH, estimate_row_gaps
from address_postcodes import tokens
from address_resolver import address_text, parse, registry_path, span_matches, street_matches
from entrance_review import survey_area
from facade_index import project_road
from frontage_partition import partition_request, saved_partitions
from frontage_references import frontage_observations, frontage_review_rows
from map_address_search import entrance_references, numbered_street_aliases
from map_address_registry import checked_footprint
from satellite_frontage import FrontageObservation, capture_versions, missing_tiles, raster_for, street_cells
from satellite_vision import apply_reviews
from street_survey import inventory, road_position

ROUTE = "/api/addresses/map-range"
FRONTAGE_LIMIT = 30
ROW_BREAK = 12
LINK_TOLERANCE = 4


@dataclass
class Roof:
    id: str
    geometry: object
    start: float
    end: float
    station: float
    front: float
    side: int
    needs_review: bool
    number: str | None = None
    estimated: bool = False


@dataclass
class Row:
    id: str
    geometry: object
    road: int
    side: int
    roofs: list[Roof]
    approximate: bool = False
    review_extent: bool = False


def polygon(geometry):
    parts = [part for part in get_parts(geometry) if part.geom_type == "Polygon" and part.area > 0]
    return unary_union(parts)


def feature(geometry, coordinate, **properties):
    def unproject(x, y):
        # Shapely's non-interleaved transform supplies arrays of ordinates.
        origin = coordinate(Point(0, 0))
        unit = coordinate(Point(1, 1))
        return origin["lng"] + x * (unit["lng"] - origin["lng"]), origin["lat"] + y * (unit["lat"] - origin["lat"])

    geographic = transform(geometry, unproject, interleaved=False)
    # Clipped rings can be a fraction of a millimetre apart in the local grid.
    # On conversion to longitude two vertices can round to the same point.
    if geographic.geom_type in ("Polygon", "MultiPolygon") and not geographic.is_valid:
        geographic = geographic.buffer(0)
    return {"type": "Feature", "geometry": mapping(geographic), "properties": properties}


def frontage_junctions(line, other_roads):
    cuts = {1: set(), -1: set()}
    for other in other_roads:
        for contact in get_parts(line.intersection(other)):
            if contact.geom_type != "Point":
                continue
            station = line.project(contact)
            along_other = other.project(contact)
            for offset in (-5, 5):
                branch = other.interpolate(min(other.length, max(0, along_other + offset)))
                _, _, side = road_position(MultiLineString([line]), branch)
                if side and line.distance(branch) >= 1:
                    cuts[side].add(station)
    return cuts


def junctions(line, other_roads):
    return {side: sorted({0, line.length, *stations})
            for side, stations in frontage_junctions(line, other_roads).items()}


def roof_on_road(identity, roof, line, side, number=None):
    vertices = [Point(vertex) for part in get_parts(roof) for vertex in part.exterior.coords[:-1]]
    if not vertices:
        return None
    offsets = [line.distance(vertex) for vertex in vertices]
    stations = [line.project(vertex) for vertex in vertices]
    start, end = min(stations), max(stations)
    center = roof.representative_point()
    if (roof.area < 16 or end - start < 2.5 or max(offsets) - min(offsets) < 3
            or line.distance(center) > FRONTAGE_LIMIT):
        return None
    ambiguous = number is None and not MIN_TERRACE_WIDTH <= end - start <= TERRACE_REVIEW_WIDTH
    return Roof(identity, roof, start, end, line.project(center), min(offsets), side, ambiguous, number)


def road_rows(paths, others, footprints, boundary):
    groups = defaultdict(list)
    lines = list(paths.geoms)
    cuts = [junctions(line, others) for line in lines]
    for identity, geometry, number in footprints:
        center = geometry.representative_point()
        line, station, side = road_position(paths, center)
        if not side or line.distance(center) < 2:
            continue
        index = lines.index(line)
        roof = roof_on_road(identity, geometry, line, side, number)
        if roof:
            section = max(i for i, value in enumerate(cuts[index][side][:-1]) if value <= station)
            groups[index, side, section].append(roof)

    rows = []
    for (index, side, section), candidates in sorted(groups.items()):
        # Rear sheds within the same frontage must not become a second house.
        roofs = [roof for roof in candidates if roof.number or not any(
            other.front + 4 < roof.front and min(roof.end, other.end) - max(roof.start, other.start)
            >= .7 * (roof.end - roof.start) for other in candidates if other is not roof
        )]
        blocks = []
        for roof in sorted(roofs, key=lambda item: (item.start, item.id)):
            if not blocks or roof.start > max(item.end for item in blocks[-1]) + ROW_BREAK:
                blocks.append([])
            blocks[-1].append(roof)
        for block in blocks:
            line = lines[index]
            local_start, local_end = cuts[index][side][section:section + 2]
            start = max(local_start, min(roof.start for roof in block))
            end = min(local_end, max(roof.end for roof in block))
            if end <= start:
                continue
            frontage = substring(line, start, end)
            front = max(2, min(roof.front for roof in block) - 1)
            depth = max(front + 4, max(roof.geometry.hausdorff_distance(
                substring(line, roof.start, roof.end)) for roof in block))
            strip = frontage.buffer(side * min(depth + 1, 34), single_sided=True)
            strip = strip.difference(line.buffer(front))
            outline = polygon(unary_union([strip, *(roof.geometry for roof in block)]).intersection(boundary))
            if not outline.is_empty:
                rows.append(Row(f"row-{index}-{side}-{len(rows)}", outline, index, side,
                                sorted(block, key=lambda roof: roof.station)))
    return rows


def rows_from_references(references, paths, limit, footprints, *, preview_sections, project):
    rows = []
    remainder = list(footprints)
    checked = unary_union([roof for _, roof, number in footprints if number])
    for identity, outline in references:
        geometry = polygon(outline.intersection(limit))
        if geometry.is_empty:
            continue
        line, _, side = road_position(paths, geometry.representative_point())
        if not side:
            continue
        roofs = []
        unassigned = []
        for footprint in remainder:
            roof_id, roof, number = footprint
            if number and geometry.covers(roof.representative_point()):
                reviewed = roof_on_road(roof_id, roof, line, side, number)
                if reviewed:
                    geometry = polygon(geometry.union(roof))
                    roofs.append(reviewed)
                    continue
            if not number and geometry.covers(roof.representative_point()):
                continue
            unassigned.append(footprint)
        walls = (pair for section in preview_sections.get(identity, ()) for pair in pairwise(section))
        for index, (left, right) in enumerate(walls, 1):
            cell = Polygon([*left, *reversed(right)])
            cell = polygon(transform(cell, project, interleaved=False).intersection(geometry))
            if cell.is_empty or checked.intersection(cell).area > .5:
                continue
            draft = roof_on_road(f"{identity}-estimate-{index}", cell, line, side)
            if draft:
                draft.estimated = draft.needs_review = True
                roofs.append(draft)
        rows.append(Row(identity, geometry, list(paths.geoms).index(line), side,
                        sorted(roofs, key=lambda roof: roof.station), approximate=True, review_extent=True))
        remainder = unassigned
    return rows, remainder


def unresolved_sections(row, line):
    unresolved = [roof.geometry for roof in row.roofs if roof.needs_review and not roof.estimated]
    if row.review_extent:
        occupied = unary_union([roof.geometry for roof in row.roofs])
        return [part for part in get_parts(polygon(row.geometry.difference(occupied))) if part.area >= 16]
    if not row.approximate:
        return unresolved
    vertices = [Point(vertex) for part in get_parts(row.geometry) for vertex in part.exterior.coords[:-1]]
    stations = [line.project(vertex) for vertex in vertices]
    depth = max(line.distance(vertex) for vertex in vertices) + 1
    gaps = []
    end = min(stations)
    # Count missing frontage stretches once, irrespective of the depth of individual roof fragments.
    for roof in sorted(row.roofs, key=lambda item: item.start):
        if roof.start - end > TERRACE_REVIEW_WIDTH:
            gaps.append((end, roof.start))
        end = max(end, roof.end)
    if max(stations) - end > TERRACE_REVIEW_WIDTH:
        gaps.append((end, max(stations)))
    roof_cover = unary_union([roof.geometry for roof in row.roofs])
    for start, end in gaps:
        region = substring(line, start, end).buffer(row.side * depth, single_sided=True)
        section = polygon(row.geometry.intersection(region).difference(roof_cover))
        if not section.is_empty:
            unresolved.append(section)
    return unresolved


def attach_references(rows, paths, references):
    linked = defaultdict(list)
    individual_roofs = {roof.id for row in rows for roof in row.roofs if not roof.needs_review}
    for ref in references:
        point = ref["point"]
        line, station, side = road_position(paths, point)
        if line.distance(point) < 1.5 or line.distance(point) > FRONTAGE_LIMIT:
            continue
        index = list(paths.geoms).index(line)
        choices = [(row, roof) for row in rows if row.side == side and row.road == index
                   for roof in row.roofs if roof.start - 2 <= station <= roof.end + 2
                   and roof.geometry.distance(point) <= LINK_TOLERANCE]
        reviewed = [(row, roof) for row, roof in choices if roof.number == ref["number"]]
        if len(reviewed or choices) != 1:
            continue
        row, roof = (reviewed or choices)[0]
        linked[roof.id].append({**ref, "row": row.id, "roof": roof.id})
    # One shared roof can support several gates, but cannot supply one label per dwelling.
    return {identity: items[0] for identity, items in linked.items() if len(items) == 1 and identity in individual_roofs}


def address_rows(rows, paths, linked, number, origin, other_roads=()):
    refs = list(linked.values())
    exact = [ref for ref in refs if ref["number"] == number]
    if len(exact) == 1:
        row = next(row for row in rows if row.id == exact[0]["row"])
        roof = next(roof for roof in row.roofs if roof.id == exact[0]["roof"])
        return [Row(row.id, roof.geometry, row.road, row.side, [roof])], exact, None, "observed"
    if not number.isdecimal():
        comparable = []
    else:
        comparable = [ref for ref in refs if ref["number"].isdecimal()
                      and int(ref["number"]) % 2 == int(number) % 2]

    brackets = []
    could_bracket = set()
    for row in rows:
        by_number = sorted((int(ref["number"]), ref["roof"], ref) for ref in comparable if ref["row"] == row.id)
        if len({value for value, _, _ in by_number}) != len(by_number):
            continue
        lower = next((entry for entry in reversed(by_number) if entry[0] < int(number)), None)
        upper = next((entry for entry in by_number if entry[0] > int(number)), None)
        if lower is None or upper is None:
            continue
        could_bracket.add(row.id)
        positions = {roof.id: index for index, roof in enumerate(row.roofs)}
        indices = [positions[identity] for _, identity, _ in by_number]
        if not (indices == sorted(indices) or indices == sorted(indices, reverse=True)):
            continue
        start, end = sorted((positions[lower[1]], positions[upper[1]]))
        roofs = row.roofs[start:end + 1]
        if row.approximate and any(roofs[0].station < cut < roofs[-1].station
                                   for cut in junctions(paths.geoms[row.road], other_roads)[row.side]):
            continue
        if (len(roofs) != (upper[0] - lower[0]) // 2 + 1 or any(roof.needs_review for roof in roofs)
                or any(second.start - first.end > 3 or first.end - second.start > 2 for first, second in pairwise(roofs))):
            continue
        ordered = roofs if positions[lower[1]] == start else list(reversed(roofs))
        target = ordered[(int(number) - lower[0]) // 2]
        brackets.append((Row(row.id, unary_union([roof.geometry for roof in roofs]).buffer(1).intersection(row.geometry),
                             row.road, row.side, roofs), [lower[2], upper[2]], target.id))
    if len(brackets) == 1:
        row, anchors, target = brackets[0]
        return [row], anchors, target, "bracketed"

    line, _, _ = road_position(paths, origin)
    nearby = [row for row in rows if paths.geoms[row.road].equals(line)]
    if not nearby:
        return [], [], None, "missing_outlines"
    # Keep all plausible same-parity sides. In their absence show the nearest row on each side.
    matching = {ref["row"] for ref in comparable}
    selected = [row for row in nearby if row.id in matching]
    if not selected or brackets:
        sides = {row.side for row in nearby}
        selected = [min((row for row in nearby if row.side == side), key=lambda row: row.geometry.distance(origin))
                    for side in sorted(sides)]
    shown = {row.id for row in selected}
    anchors = [ref for ref in refs if ref["row"] in shown]
    if number.isdecimal() and not comparable:
        by_row = defaultdict(set)
        for ref in anchors:
            if ref["number"].isdecimal() and int(ref["number"]) % 2 != int(number) % 2:
                by_row[ref["row"]].add(ref["number"])
        opposite_evidence = [row for row in selected if len(by_row[row.id]) >= 2]
        if len(opposite_evidence) == 1 and len(selected) == 2:
            selected = [row for row in selected if row.side != opposite_evidence[0].side]
            return selected, anchors, None, "opposite_parity"
    reason = "uncertain_frontage" if could_bracket & shown else "missing_neighbors"
    return selected, anchors, None, reason


def map_range(payload, *, include_partitions=True, include_vision=True):
    if (not isinstance(payload, dict) or not {"address"} <= payload.keys() <= {"address", "seed", "frontage"}
            or payload.get("frontage") not in (None, "satellite", "investigate")):
        raise ValueError("Send an address and an optional map starting point.")
    address = address_text(payload["address"])
    coverage, streets, _, _, _ = survey_area()
    words = tokens(address)
    locality = span_matches(words, coverage["names"])
    if locality:
        streets = numbered_street_aliases(streets, coverage["locality"])
    if not locality and not street_matches(words, streets, locality, allow_typo=False):
        return {"status": "outside_survey"}
    if outside_malaysia(address, None):
        return {"status": "needs_clarification", "reason": "unsupported_country"}
    parsed = parse(address, coverage, streets, allow_street_scope=True, allow_area_scope=True, require_postcode=True)
    if isinstance(parsed, dict):
        return parsed
    street, number = parsed
    roads, outlines, _, boundary, _ = inventory()
    result = {"status": "ready", "kind": "address" if number else "street" if street else "locality",
              "locality": coverage["locality"], "postcode": coverage["postcode"], "street": street,
              "houseNumber": number, "boundary": mapping(boundary), "bounds": list(boundary.bounds)}
    entry = next((item for item in streets if item["name"] == street), {})
    street_label = next((alias for alias in entry.get("aliases", ()) if span_matches(words, [tokens(alias)])), None)
    if street_label:
        result["streetLabel"] = street_label
    if not number and payload.get("frontage") in ("satellite", "investigate"):
        result = satellite_range(result, street, include_vision=include_vision)
        if street and payload["frontage"] == "investigate":
            from google_survey_jobs import ledger, road_for
            from street_frontage import prepare_range
            return prepare_range(result, road_for(street), ledger())
        return result
    if not street:
        locality_range(result, coverage, roads, outlines, boundary)
    else:
        street_range(result, coverage, roads, outlines, boundary, street, number, payload.get("seed"))
    if not number and include_partitions:
        apply_partitions(result, saved_partitions(registry_path(), street))
    return result


def edit_partition(payload):
    roads, _, _, boundary, _ = inventory()
    coverage = survey_area()[0]

    def protected():
        preview = map_range({"address": f"{coverage['locality']}, {coverage['postcode']}"}, include_partitions=False)
        return [shape(item["geometry"]) for item in preview["geometry"]["features"] if item["properties"].get("registered")]

    result = partition_request(payload, registry_path(), boundary, roads, protected)
    if result.get("saved", {}).get("street"):
        from google_survey_jobs import ledger, road_for
        from survey_households import household_report
        household_report(ledger(), road_for(result["saved"]["street"]))
    return result


def estimate_locality_row(row, line):
    mapped = [roof for roof in row.roofs if not roof.needs_review]
    source_roofs = unary_union([roof.geometry for roof in row.roofs])
    if len(mapped) >= 2:
        road = substring(line, min(roof.start for roof in mapped), max(roof.end for roof in mapped))
        # Fit only a nearly straight frontage. Wide shared roofs need evidence of the surrounding pitch.
        if road.geom_type == "LineString" and road.hausdorff_distance(LineString([road.coords[0], road.coords[-1]])) <= 1.5:
            footprints = [(roof.id, roof.geometry) for roof in mapped]
            anchors = [(roof.id, roof.geometry, roof.geometry.representative_point()) for roof in mapped]
            for identity, cell in estimate_row_gaps(row.geometry, anchors, footprints, road):
                if (source_roofs.intersection(cell).area >= .5 * cell.area
                        and all(cell.intersection(roof.geometry).area <= .5 for roof in mapped)):
                    draft = roof_on_road(identity, cell, line, row.side)
                    if draft:
                        draft.estimated = draft.needs_review = True
                        row.roofs.append(draft)
    for roof in mapped:
        if not roof.number:
            roof.estimated = roof.needs_review = True
    row.roofs.sort(key=lambda roof: roof.station)


def locality_range(result, coverage, roads, outlines, boundary):
    geometry = []
    pending = []
    houses = []
    covered = set()
    for street in sorted(roads, key=lambda value: (value.startswith("osm:"), value)):
        if not outlines.get(street) and not frontage_review_rows(street):
            continue
        preview = street_range({}, coverage, roads, outlines, boundary, street, overview=True)
        for item in preview["geometry"]["features"]:
            props = item["properties"]
            kind = props["kind"]
            if kind not in ("row", "house", "unresolved"):
                continue
            props["street"] = street if not street.startswith("osm:") else None
            props["id"] = f"{street}/{props['id']}"
            props["rowId"] = f"{street}/{props['rowId']}"
            if kind == "house":
                houses.append((item, shape(item["geometry"]), bool(preview.get("frontageReview"))))
            elif kind == "unresolved":
                pending.append(item)
            else:
                geometry.append(item)

    # At corners, keep one candidate per overlapping footprint. Saved and traced outlines take priority.
    accepted = []
    for item, outline, traced in sorted(houses, key=lambda candidate: (candidate[0]["properties"]["estimated"], not candidate[2])):
        if any(outline.intersection(other).area * 111_320 ** 2 > .5 for other in accepted):
            continue
        props = item["properties"]
        props["ordinal"] = len(accepted) + 1
        if props["street"]:
            covered.add(props["street"])
        accepted.append(outline)
        geometry.append(item)
    occupied = unary_union(accepted)
    for item in pending:
        opportunity = polygon(shape(item["geometry"]).difference(occupied))
        if opportunity.area * 111_320 ** 2 >= 16:
            geometry.append({**item, "geometry": mapping(opportunity)})
    result.update(geometry={"type": "FeatureCollection", "features": geometry},
                  totals=range_totals(geometry),
                  streetsCovered=len(covered),
                  streetsWithoutOutlines=sum(street not in covered and not street.startswith("osm:") for street in roads))
    return result


def range_totals(features):
    houses = [item["properties"] for item in features if item["properties"]["kind"] == "house"]
    estimated = sum(item["estimated"] for item in houses)
    return {"mapped": len(houses) - estimated, "estimated": estimated,
            "unresolved": sum(item["properties"]["kind"] == "unresolved" for item in features)}


SATELLITE_LOCK = Lock()


def share_house_wall(left, right):
    return (left.distance(right) <= .05 and left.intersection(right).area <= .05
            and left.boundary.intersection(right.boundary).length >= 2.)


def exclusive_frontages(proposals, priorities):
    """Assign each roof to one frontage across all roads, including rear service lanes."""
    # Overlay on a common metric grid. Floating-point slivers otherwise join
    # disconnected pieces until serialization back to WGS84 splits them again.
    snapped, houses_by_bounds = [], defaultdict(list)
    for name, original in proposals:
        item = replace(original, outline=set_precision(original.outline, .00001))
        if item.pending:
            snapped.append((name, item))
            continue
        same_bounds = houses_by_bounds[name, item.row, item.outline.bounds]
        order = (item.checked_approach, not item.anchors, item.support, -item.setback, -item.station)
        original_stations = set() if item.anchors else {item.station}
        for index, (saved, stations) in enumerate(same_bounds):
            if item.outline.equals(saved.outline):
                stations.update(original_stations)
                if order > (saved.checked_approach, not saved.anchors, saved.support, -saved.setback, -saved.station):
                    same_bounds[index] = item, stations
                break
        else:
            same_bounds.append((item, original_stations))
    equivalent_stations = {}
    for (name, _, _), items in houses_by_bounds.items():
        for item, stations in items:
            snapped.append((name, item))
            equivalent_stations[id(item)] = stations
    rows = defaultdict(list)
    for name, item in snapped:
        if not item.pending and not item.anchors:
            rows[name, item.row].append(item)
    connected = {}
    for items in rows.values():
        chain = []
        for item in sorted(items, key=lambda house: house.station):
            if chain and not share_house_wall(chain[-1].outline, item.outline):
                connected.update((id(house), len(chain)) for house in chain)
                chain = []
            chain.append(item)
        connected.update((id(house), len(chain)) for house in chain)

    def ownership(entry):
        name, item = entry
        # Continuous side-by-side roofs provide stronger evidence of orientation
        # than a single candidate seen sideways from an intersecting street.
        support = item.support + .55 * min(4, connected.get(id(item), 0))
        return not item.checked_approach, bool(item.anchors), priorities[name], -support, item.setback, name, item.row, item.station

    ranked = sorted(snapped, key=ownership)
    tree = STRtree([candidate.outline for _, candidate in ranked])
    occupied, gaps, selected = {}, defaultdict(list), []
    measured = {}
    for index, (name, item) in enumerate(ranked):
        if item.pending:
            gaps[name, item.row].append(item)
            continue
        geom = item.outline
        neighbors = [occupied[i] for i in sorted(tree.query(geom, predicate="intersects")) if i in occupied]
        if neighbors:
            geom = geom.difference(unary_union(neighbors))
        if geom.geom_type != "Polygon":
            geom = max((p for p in get_parts(geom) if p.geom_type == "Polygon"), key=lambda p: p.area,
                       default=Polygon())
        if geom.is_empty or geom.area < .82 * item.outline.area:
            # Preserve substantial unassigned portions of conflicting proposals as a review span.
            gaps[name, item.row].append(item)
            continue
        if item.anchors:
            # A recovered roof is supported by its final neighbors on the same
            # street. It must not award continuity or ownership to its anchors.
            chain = {station: measured.get((name, item.row, station)) for station in item.anchors}
            chain[item.station] = geom
            outlines = [chain[station] for station in sorted(chain)]
            if any(roof is None for roof in outlines) or not all(share_house_wall(a, b) for a, b in pairwise(outlines)):
                gaps[name, item.row].append(item)
                continue
        else:
            for station in equivalent_stations[id(item)]:
                measured[name, item.row, station] = geom
        occupied[index] = geom
        selected.append((name, item, geom))
    assigned = unary_union(list(occupied.values()))
    for (name, _), pieces in sorted(gaps.items(), key=lambda group: (priorities[group[0][0]], group[0])):
        geom = unary_union([p.outline for p in pieces]).difference(assigned)
        parts = [part for part in get_parts(geom) if part.geom_type == "Polygon" and part.area >= 28
                 and not part.buffer(-1.4).is_empty]
        if parts:
            marker = replace(pieces[0], pending=True)
            selected.extend((name, marker, part) for part in parts)
            assigned = assigned.union(unary_union(parts))
    return sorted(selected, key=lambda entry: (entry[0], entry[1].station, entry[1].row, entry[1].pending))


@lru_cache(maxsize=1)
def satellite_inventory(versions):
    roads, outlines, _, boundary, _ = inventory()
    geographic = {}
    for name, parts in roads.items():
        merged = linemerge([shape(part["geometry"]) for part in parts])
        geographic[name] = MultiLineString([merged]) if merged.geom_type == "LineString" else merged
    all_roads = MultiLineString([line for road in geographic.values() for line in road.geoms])
    _, project, coordinate, _ = project_road(all_roads, [])
    limit = transform(boundary, project, interleaved=False)
    paths = {name: transform(road, project, interleaved=False) for name, road in geographic.items()}
    raster = raster_for(boundary, versions)
    by_resolution = defaultdict(list)
    for image in raster.rasters if raster else ():
        by_resolution[image.resolution].append(image.footprint)
    coverage_levels = [(resolution, transform(unary_union(parts), project, interleaved=False).intersection(limit))
                       for resolution, parts in sorted(by_resolution.items())]
    captured = unary_union([covered for _, covered in coverage_levels])
    buildings = unary_union([transform(shape(item["geometry"]), project, interleaved=False)
                             for items in outlines.values() for item in items]).buffer(1.25)
    scopes = {name: road.buffer(33).intersection(limit) for name, road in paths.items()}
    priorities = {name: (all(item["properties"]["class"] in ("service", "track") for item in parts),
                         name.startswith("osm:")) for name, parts in roads.items()}
    observations = defaultdict(list)
    for check in frontage_observations():
        name = check["street"]
        if name not in paths:
            continue
        site = Point(*project(*check["point"]))
        line, station, side = road_position(paths[name], site)
        if side:
            observations[name].append(FrontageObservation(list(paths[name].geoms).index(line), side, station,
                                                         line.distance(site), check["entrance"]))
    proposals = []
    for name, road in paths.items():
        if not raster or not scopes[name].intersects(captured):
            continue
        neighbors = [(key, other) for key, other in paths.items() if key != name and road.distance(other) < 72.]
        lines = [line for _, other in neighbors for line in other.geoms]
        named = unary_union([other for key, other in neighbors if not key.startswith("osm:")])
        candidates = street_cells(road, raster, coordinate, captured, lambda line: frontage_junctions(line, lines),
                                  unary_union(lines), named, buildings, observations=observations[name])
        proposals.extend((name, item) for item in candidates)
    features = defaultdict(list)
    by_row = defaultdict(list)
    for name, item, geometry in exclusive_frontages(proposals, priorities):
        row_id = f"{name}/row-{item.row}"
        group = by_row[name, row_id]
        kind = "unresolved" if item.pending else "house"
        props = {"label": "待分户"} if item.pending else {"estimated": True, "needsReview": True}
        if not item.pending and not item.anchors:
            props["countBasis"] = "visible_walls"
        if not item.pending and item.checked_approach:
            props["frontageChecked"] = True
        features[name].append(feature(geometry, coordinate, kind=kind, street=name if not name.startswith("osm:") else None,
                                      id=f"{row_id}/{len(group) + 1}", rowId=row_id, **props))
        group.append(geometry)
    for (name, row_id), parts in by_row.items():
        features[name].append(feature(unary_union(parts), coordinate, kind="row", id=row_id, rowId=row_id,
                                      approximate=True, reviewExtent=True))
    return geographic, scopes, limit, captured, coordinate, features, coverage_levels, project


def satellite_snapshot():
    # Overlapping UI requests share the same completed survey. A changed image or
    # newly completed capture gets a new revision and an independent set of cells.
    with SATELLITE_LOCK:
        versions = capture_versions()
        return versions, satellite_inventory(versions)


def satellite_selection_frontage(area, houses, candidates, roads):
    names = {props["street"] for props, _, _ in houses}
    if len(names) > 1:
        return {"status": "ambiguous"}
    street = next(iter(names), None)
    if street not in roads:
        return {"status": "none"}

    road, project, coordinate, _ = project_road(roads[street], [])
    positions = [road_position(road, Point(project(anchor.x, anchor.y))) for _, _, anchor in houses]
    line, _, side = positions[0]
    if not side or any(other_side != side or not other.equals(line) for other, _, other_side in positions):
        return {"status": "ambiguous"}

    for candidate, (_, outline, _), (_, station, _) in zip(candidates, houses, positions, strict=True):
        point = coordinate(line.interpolate(station))
        road_point = [point["lng"], point["lat"]]
        face = nearest_points(outline.boundary, Point(road_point))[0]
        candidate["roadPoint"] = road_point
        if area.covers(face):
            candidate["coordinates"] = list(face.coords[0])
    path = next(geographic for local, geographic in zip(road.geoms, roads[street].geoms, strict=True) if local.equals(line))
    return {"status": "matched", "name": street, "path": list(path.coords), "source": "OpenStreetMap"}


def satellite_selection(area, *, sightline=None, partition_path=None, census=False):
    if not inventory()[3].covers(area):
        return None
    versions, (roads, _, _, captured, coordinate, by_street, _, project) = satellite_snapshot()
    selected = transform(area, project, interleaved=False)
    covered = selected.intersection(captured).area
    if not covered:
        return None

    extent = area if sightline is None else area.union(sightline)
    proposals = [item for parts in by_street.values() for item in parts
                 if item["properties"]["kind"] in ("house", "unresolved") and extent.intersects(shape(item["geometry"]))]
    reviewed, _ = apply_reviews(proposals, versions)
    drafts = [d for d in saved_partitions(partition_path or registry_path()) if extent.intersects(shape(d["outline"]))]
    if drafts:
        partitioned = {"kind": "selection", "geometry": {"features": reviewed}}
        apply_partitions(partitioned, drafts)
        reviewed = [f for f in partitioned["geometry"]["features"] if f["properties"]["kind"] in ("house", "unresolved")]
    houses, unresolved, obstructions = [], [], []
    if sightline is not None:
        # A gap in the imagery can conceal a nearer building anywhere along the viewing ray.
        corridor = transform(sightline, project, interleaved=False).buffer(.25)
        unknown = corridor.difference(captured)
        if not unknown.is_empty:
            obstructions.append(feature(unknown, coordinate)["geometry"])
    for item in reviewed:
        props = item["properties"]
        outline = shape(item["geometry"])
        if props["kind"] == "unresolved":
            if sightline is not None and sightline.intersects(outline):
                obstructions.append(item["geometry"])
            clipped = polygon(outline.intersection(area))
            if transform(clipped, project, interleaved=False).area >= 1:
                unresolved.append({**item, "geometry": mapping(clipped)})
            continue
        # Count a house once and retain its whole outline along the edge of a crop.
        anchor = outline.representative_point()
        if area.covers(anchor):
            houses.append((props, outline, anchor))
        elif sightline is not None and sightline.intersects(outline):
            obstructions.append(item["geometry"])
    if not houses and not unresolved:
        return None

    candidates, outlines = [], []
    for props, outline, anchor in houses:
        common = {"id": props["id"], "estimated": True, "rowId": props.get("rowId")}
        point = list(anchor.coords[0])
        candidates.append({**common, "coordinates": point, "roofAnchor": point})
        basis = ("manual_dividers" if props.get("draftId") else
                 "observed_entrance" if props.get("frontageChecked") else props.get("countBasis"))
        outlines.append({**common, "anchor": point, "geometry": mapping(outline),
                         **({"countBasis": basis} if census or sightline is not None else {}),
                         **({"street": props["street"], "road": list(min(roads[props["street"]].geoms,
                             key=anchor.distance).coords)} if census and props.get("street") in roads else {})})
    frontage = satellite_selection_frontage(area, houses, candidates, roads)
    return {"candidates": candidates, "footprints": outlines, "footprintCount": len(outlines),
            "needsCount": bool(unresolved), "frontage": frontage,
            **({"sightlineObstructions": obstructions} if sightline is not None else {}),
            "satellite": {"coverage": round(covered / selected.area, 4), "unresolved": unresolved}}


def satellite_range(result, street, *, include_vision=True):
    versions, (roads, scopes, limit, captured, coordinate, by_street, coverage_levels, _) = satellite_snapshot()
    names = [street] if street is not None else sorted(roads)
    extent = scopes[street] if street is not None else limit
    features = []
    ordinal = 0
    proposals = [item for name in names for item in by_street.get(name, ())]
    proposals, reviews = apply_reviews(proposals, versions) if include_vision else (proposals, {})
    for item in proposals:
        props = item["properties"]
        if props["kind"] == "house":
            ordinal += 1
            item = {**item, "properties": {**props, "ordinal": ordinal}}
        features.append(item)
    if street is not None and not features:
        features.append({"type": "Feature", "geometry": mapping(roads[street]),
                         "properties": {"kind": "road", "id": f"{street}/road"}})
    missing = extent.difference(captured)
    gaps = []
    gap_polygons = []
    for index, gap in enumerate(get_parts(missing)):
        if gap.geom_type != "Polygon" or gap.area < 1:
            continue
        gap_feature = feature(gap, coordinate, kind="missing-imagery", id=f"missing-{index}")
        features.append(gap_feature)
        geographic_gap = shape(gap_feature["geometry"])
        gaps.append(list(geographic_gap.bounds))
        gap_polygons.append(geographic_gap)
    if street is not None:
        result["bounds"] = list(unary_union([roads[street], *(shape(f["geometry"]) for f in features)]).bounds)
    missing_names = [name for name in names if not name.startswith("osm:") and scopes[name].intersection(missing).area >= 1.]
    missing_lanes = sum(name.startswith("osm:") and scopes[name].intersection(missing).area >= 1. for name in names)
    coverage = 1 - missing.area / extent.area if extent.area else 0.
    resolution = next((level for level, covered in coverage_levels if extent.intersection(covered).area > 0), None)
    result.update(geometry={"type": "FeatureCollection", "frontageSource": "satellite", "street": street,
                            "features": features}, totals=range_totals(features),
                  satelliteScan={"coverage": round(coverage, 4), "metersPerPixel": round(resolution, 3) if resolution else None,
                                 "missingAreas": gaps, "missingTiles": missing_tiles(unary_union(gap_polygons)),
                                 "missingStreets": missing_names, "missingUnnamedRoads": missing_lanes, **reviews})
    checked = sum(item["properties"].get("frontageChecked", False) for item in features)
    if checked:
        result["satelliteScan"]["checkedApproaches"] = checked
    return result


def apply_partitions(result, drafts):
    if not drafts:
        return
    original = result["geometry"]["features"]
    checked = unary_union([shape(item["geometry"]) for item in original if item["properties"].get("registered")])
    active = [(draft, shape(draft["outline"])) for draft in drafts]
    active = [(draft, outline) for draft, outline in active if outline.intersection(checked).area * 111_320 ** 2 <= .5]
    edited = unary_union([outline for _, outline in active])
    features = []
    for item in original:
        props = item["properties"]
        kind = props["kind"]
        if kind == "review-label":
            continue
        if kind in ("house", "unresolved") and not props.get("registered"):
            outline = shape(item["geometry"])
            if outline.intersection(edited).area * 111_320 ** 2 > .5:
                remaining = polygon(outline.difference(edited))
                if remaining.area * 111_320 ** 2 >= 16:
                    features.append({"type": "Feature", "geometry": mapping(remaining),
                                     "properties": {**props, "kind": "unresolved", "label": "待分户",
                                                    "estimated": False, "ordinal": None}})
                continue
        features.append(item)
    for draft, _ in active:
        identity = f"partition/{draft['id']}"
        common = {"rowId": identity, "street": draft["street"], "draftId": draft["id"]}
        features.append({"type": "Feature", "geometry": draft["outline"],
                         "properties": {**common, "kind": "row", "id": identity, "reviewExtent": True}})
        for index, part in enumerate(draft["parts"], 1):
            features.append({"type": "Feature", "geometry": part,
                             "properties": {**common, "kind": "house", "id": f"{identity}/{index}",
                                            "estimated": True, "needsReview": True, "label": "手工分界"}})
    ordinal = pending = 0
    for item in features[:]:
        props = item["properties"]
        if props["kind"] == "house":
            ordinal += 1
            props["ordinal"] = ordinal
        if props["kind"] == "unresolved":
            pending += 1
            props["label"] = f"待分户 {pending}"
            if result["kind"] == "street":
                features.append({"type": "Feature", "geometry": mapping(shape(item["geometry"]).representative_point()),
                                 "properties": {"kind": "review-label", "label": props["label"]}})
    result["geometry"]["features"] = features
    result["totals"] = range_totals(features)
    result["partitions"] = [draft for draft, _ in active]


def street_range(result, coverage, roads, outlines, boundary, street, number=None, seed=None, *, overview=False):
    paths = linemerge([shape(item["geometry"]) for item in roads[street]])
    geographic = MultiLineString([paths]) if paths.geom_type == "LineString" else paths
    paths, project, coordinate, _ = project_road(geographic, [])
    limit = transform(boundary, project, interleaved=False)
    competing = [(name, transform(shape(item["geometry"]), project, interleaved=False))
                 for name, items in roads.items() if name != street for item in items]
    other_roads = [line for _, line in competing]
    review_rows = frontage_review_rows(street)
    reference_areas = [(item["id"], transform(shape(item["geometry"]), project, interleaved=False))
                       for item in review_rows]

    references = entrance_references(coverage, street, include_footprints=True)
    footprints = []
    for ref in references:
        if not ref.get("footprint") or tokens(ref.get("approachStreet") or "") != tokens(street):
            continue
        try:
            roof = checked_footprint(ref["footprint"], Point(ref["point"]))
        except ValueError:
            continue
        if sum(roof.covers(Point(other["point"])) for other in references) > 1:
            continue
        footprints.append((ref["addressId"], transform(roof, project, interleaved=False), ref["number"]))
    reviewed_roofs = [roof for _, roof, _ in footprints]
    for item in outlines[street]:
        roof = transform(shape(item["geometry"]), project, interleaved=False)
        if item["properties"]["frontage_ambiguous"]:
            frontage_distance = roof.distance(paths)
            in_reference = any(area.covers(roof.representative_point()) for _, area in reference_areas)
            if any(roof.distance(line) < frontage_distance + 4 for name, line in competing if not name.startswith("osm:")) and not in_reference:
                continue
            if any(roof.distance(line) < frontage_distance - 7 for line in other_roads):
                continue
        if any(roof.intersection(reviewed).area > .5 * roof.area for reviewed in reviewed_roofs):
            continue
        footprints.append((item["id"], roof, None))
    footprints = [(identity, clipped, read) for identity, roof, read in footprints
                  if not (clipped := polygon(roof.intersection(limit))).is_empty]
    preview_sections = ({item["id"]: item["properties"].get("estimatedSections", ()) for item in review_rows}
                        if number is None else {})
    rows, unassigned = rows_from_references(reference_areas, paths, limit, footprints,
                                           preview_sections=preview_sections, project=project)
    other_rows = road_rows(paths, other_roads, unassigned, limit)
    if review_rows:
        for row in other_rows:
            row.roofs = [roof for roof in row.roofs if roof.number]
            row.review_extent = True
    elif overview:
        for row in other_rows:
            estimate_locality_row(row, paths.geoms[row.road])
    rows.extend(other_rows)
    refs = [{**ref, "point": Point(project(*ref["point"]))} for ref in references
            if boundary.covers(Point(ref["point"])) and tokens(ref.get("approachStreet") or street) == tokens(street)]
    linked = attach_references(rows, paths, refs)
    anchors = []
    inferred = None
    reason = "missing_outlines" if not rows else None
    origin = paths.interpolate(.5, normalized=True)
    if number:
        if number.isdecimal():
            numbered = [ref for ref in refs if ref["number"].isdecimal()]
            nearest = min(numbered, key=lambda ref: (int(ref["number"]) % 2 != int(number) % 2,
                                                    abs(int(ref["number"]) - int(number))), default=None)
            if nearest:
                origin = nearest["point"]
        if (isinstance(seed, dict) and seed.get("country") == "MY" and seed.get("postcode") == coverage["postcode"]
                and isinstance(seed.get("street"), str) and tokens(seed["street"]) == tokens(street)
                and isinstance(seed.get("point"), dict)):
            lng, lat = (seed["point"].get(key) for key in ("lng", "lat"))
            if all(type(value) in (float, int) for value in (lng, lat)) and boundary.covers(Point(lng, lat)):
                point = Point(project(lng, lat))
                if point.distance(paths) <= FRONTAGE_LIMIT:
                    origin = point
        camera_road, _, _ = road_position(paths, origin)
        result["streetPoint"] = coordinate(camera_road.interpolate(camera_road.project(origin)))
        rows, anchors, inferred, reason = address_rows(rows, paths, linked, number, origin, other_roads)
    geometry = []
    candidate_count = pending_count = 0
    for row in rows:
        geometry.append(feature(row.geometry, coordinate, kind="row", id=row.id, rowId=row.id,
                                side="left" if row.side == 1 else "right", approximate=row.approximate,
                                reviewExtent=row.review_extent))
        for roof in row.roofs:
            if roof.needs_review and not roof.estimated:
                continue
            ref = linked.get(roof.id)
            label = f"实读 {ref['number']}" if ref else f"推测 {number}" if roof.id == inferred else ""
            candidate_count += 1
            geometry.append(feature(roof.geometry, coordinate, kind="house", id=roof.id, rowId=row.id, label=label,
                                    needsReview=roof.needs_review, estimated=roof.estimated,
                                    ordinal=candidate_count, inferred=roof.id == inferred, registered=bool(roof.number)))
        for section in unresolved_sections(row, paths.geoms[row.road]):
            pending_count += 1
            label = f"待分户 {pending_count}"
            geometry.append(feature(section, coordinate, kind="unresolved", id=f"{row.id}-review-{pending_count}",
                                    rowId=row.id, label=label))
            geometry.append(feature(section.representative_point(), coordinate, kind="review-label", label=label))
    label_refs = anchors if number else [linked[roof.id] for row in rows for roof in row.roofs if roof.id in linked]
    for ref in label_refs:
        geometry.append(feature(ref["point"], coordinate, kind="label", label=f"实读 {ref['number']}"))
    if inferred:
        roof = next(roof for row in rows for roof in row.roofs if roof.id == inferred)
        geometry.append(feature(roof.geometry.representative_point(), coordinate, kind="label", label=f"推测 {number}"))
    if not rows:
        geometry.append(feature(paths.intersection(limit), coordinate, kind="road"))
    estimated_count = sum(item["properties"].get("estimated", False) for item in geometry)
    totals = {"mapped": candidate_count - estimated_count, "estimated": estimated_count, "unresolved": pending_count}
    result.update(geometry={"type": "FeatureCollection", "features": geometry}, reason=reason, totals=totals,
                  anchors=[ref["number"] for ref in anchors])
    if review_rows and not number:
        entrances = [entrance for item in review_rows for entrance in item["properties"].get("entrances", ())
                     if boundary.covers(Point(entrance["point"]))]
        for index, entrance in enumerate(entrances, 1):
            geometry.append(feature(Point(project(*entrance["point"])), coordinate, kind="reviewed-entrance",
                                    id=entrance["id"], label=f"入口 {index}"))
            front = transform(shape({"type": "LineString", "coordinates": entrance["front"]}), project,
                              interleaved=False).intersection(limit)
            if not front.is_empty:
                geometry.append(feature(front, coordinate, kind="reviewed-frontage",
                                        id=f"{entrance['id']}-front", label=entrance["description"]))
        result["frontageReview"] = {"entrances": entrances}
    view = unary_union([*(row.geometry for row in rows), *(ref["point"] for ref in anchors)]) if rows else paths
    west, south, east, north = view.bounds
    start, end = coordinate(Point(west, south)), coordinate(Point(east, north))
    result["bounds"] = [start["lng"], start["lat"], end["lng"], end["lat"]]
    return result
