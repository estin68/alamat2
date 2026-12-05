"""Map the committed part of a street census while the remaining streets are pending."""

import json
from functools import lru_cache

from shapely import get_parts, union_all
from shapely.geometry import mapping, shape

from house_survey_census import reviewed_plan, segments
from house_survey_geometry import SurveyGeometry


@lru_cache(maxsize=4)
def _checked_outlines(area_json, start_json, checkpoints, completed):
    geo = SurveyGeometry(shape(json.loads(area_json)))
    proposals = [item for _, raw in checkpoints for item in json.loads(raw)]
    results = dict(completed)
    stages = [
        (row, json.loads(results[key]))
        for row in segments(geo, proposals)
        if (key := row.key()) in results
    ]
    if not stages:
        return None, "[]"
    # Only the worker reconciles the whole plan. Review this subset with the same
    # gate identity and gap rules, leaving the unscanned areas as satellite candidates.
    homes, gaps, _ = reviewed_plan(geo, json.loads(start_json), ([], [], []), stages)
    territory = union_all([row.core() for row, _ in stages] + [geo.polygon(home) for home in homes])
    return geo.geographic(territory), json.dumps([*gaps, *homes])


def census_preview(area_json, start_json, checkpoints, completed, preliminary):
    """Return selectable gate evidence, reviewed gaps, and remaining candidates."""
    if not completed:
        return list(preliminary["outlines"])
    territory, reviewed = _checked_outlines(area_json, start_json, checkpoints, completed)
    if territory is None:
        return list(preliminary["outlines"])

    pending = []
    for item in preliminary["outlines"]:
        polygon = shape(item["geometry"])
        if not polygon.intersects(territory):
            pending.append(item)
            continue
        uncovered = polygon.difference(territory.buffer(1e-10))
        parts = [part for part in get_parts(uncovered) if part.geom_type == "Polygon" and not part.is_empty]
        if parts:
            pending.append({**item, "geometry": mapping(union_all(parts))})
    return [*pending, *json.loads(reviewed)]
