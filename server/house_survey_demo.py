"""Show published Open Buildings footprints alongside archived Temiang homes."""

import os
from functools import cache
from math import dist
from pathlib import Path

from shapely import STRtree, get_parts, union_all
from shapely.geometry import MultiPolygon, box, mapping, shape

from house_survey_geometry import SurveyGeometry
from house_survey_preview import separate_conflicts
from house_survey_store import parsed


DEMO_BUILDINGS = Path(__file__).with_name("data") / "temiang-google-open-buildings.geojson"


def demo_enabled():
    return os.environ.get("ALAMAT_HOUSE_SURVEY_DEMO") == "1"


@cache
def read_buildings(path):
    try:
        data = parsed(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    buildings = {}
    for feature in data["features"]:
        footprint = shape(feature["geometry"])
        if footprint.geom_type not in ("Polygon", "MultiPolygon") or not footprint.is_valid or footprint.is_empty:
            continue
        properties = feature["properties"]
        key = feature.get("id") or properties.get("id") or properties["full_plus_code"]
        confidence = properties["confidence"]
        geometry_key = footprint.normalize().wkb
        previous = buildings.get(geometry_key)
        if previous is None or confidence > previous[1]:
            buildings[geometry_key] = (key, confidence, footprint)
    records = tuple(buildings.values())
    return box(*data["bbox"]), data["attribution"], records, STRtree([record[2] for record in records])


def needs_review(footprint):
    if footprint.area < 250:
        return False
    sides = list(footprint.minimum_rotated_rectangle.exterior.coords)
    return footprint.area >= 500 or any(dist(a, b) >= 25 for a, b in zip(sides, sides[1:]))


def demo_outlines(area, start, saved):
    """Use the saved household order and keep roof references separate."""
    data = read_buildings(DEMO_BUILDINGS)
    if data is None:
        return None
    bounds, attribution, buildings, index = data
    within = bounds.covers(area)
    scope = area if within else area.intersection(bounds)
    if scope.area == 0:
        return None

    geo = SurveyGeometry(area)
    archive = [*saved["houses"], *saved["gaps"]]
    occupied = union_all([shape(item["geometry"]) for item in archive])
    proposals = []
    for idx in sorted(index.query(scope, predicate="intersects")):
        key, confidence, footprint = buildings[idx]
        visible = footprint.intersection(scope)
        if occupied.intersects(visible):
            uncovered = visible.difference(occupied)
            if uncovered.area < visible.area * .5 or occupied.covers(visible.representative_point()):
                continue
            visible = uncovered
        parts = [part for part in get_parts(visible)
                 if part.geom_type == "Polygon" and geo.local(part).area >= 8]
        if not parts:
            continue
        clipped = parts[0] if len(parts) == 1 else MultiPolygon(parts)
        proposals.append({"slotId": f"demo-{key}", "geometry": mapping(clipped), "confidence": confidence,
                          "review": needs_review(geo.local(footprint))})

    accepted, overlaps = separate_conflicts(proposals, geo)
    houses = [{**item, "source": "archive"} for item in saved["houses"]]
    gaps = [{**item, "source": "archive"} for item in saved["gaps"]]
    gaps.extend({**item, "source": "open_buildings"} for item in overlaps)
    roof_references = []
    for item in accepted:
        outline = {"id": item["slotId"], "geometry": item["geometry"], "confidence": item["confidence"],
                   "source": "open_buildings"}
        if item["review"]:
            gaps.append({**outline, "issue": "unresolved_row", "reviewRequired": True})
        else:
            roof_references.append(outline)
    return {"houses": houses, "gaps": gaps, "roofReferences": roof_references, "roofCount": len(roof_references),
            "openCount": 0, "archiveCount": len(houses),
            "coverage": "within" if within else "partial", "attribution": attribution}
