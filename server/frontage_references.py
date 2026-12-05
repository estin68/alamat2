"""Survey extents and observed entrances for frontage reviews."""

import json
from functools import cache
from pathlib import Path

from entrance_review import AREA_FILE


@cache
def frontage_observations():
    """Return surveyed approach and site observations, without supplying roof polygons."""
    return json.loads(AREA_FILE.read_text()).get("frontageObservations", [])


@cache
def frontage_references():
    path = Path(__file__).with_name("data") / "temiang-frontage-references.geojson"
    return json.loads(path.read_text())["features"]


@cache
def frontage_review_rows(street):
    return tuple(row for row in frontage_references() if row["properties"]["street"] == street)
