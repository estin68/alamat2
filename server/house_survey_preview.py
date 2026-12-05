"""Read historical survey geometry for a selection without opening its images."""

from collections import defaultdict
from functools import cache
from pathlib import Path

from shapely import STRtree, get_parts, total_bounds, union_all
from shapely.geometry import MultiPolygon, box, mapping, shape

from frontage_partition import partition
from house_survey_geometry import SurveyGeometry, coordinate, position
from house_survey_google import plate_literal
from house_survey_store import parsed


COUNTED = {"visible_walls", "manual_dividers", "observed_entrance"}


@cache
def outline_corrections():
    path = Path(__file__).with_name("data") / "temiang-outline-corrections.json"
    return parsed(path.read_text(encoding="utf-8"))


def separate_conflicts(candidates, geo):
    """Keep uncontested archives and leave intersecting household claims for review."""
    footprints = [shape(candidate["geometry"]) for candidate in candidates]
    local = [geo.local(footprint) for footprint in footprints]
    index = STRtree(local)
    checked = set()
    accepted, gaps = [], []
    for first in range(len(candidates)):
        if first in checked:
            continue
        checked.add(first)
        group, pending = [first], [first]
        while pending:
            i = pending.pop()
            for j in index.query(local[i]):
                if j in checked or local[i].intersection(local[j]).area <= 1:
                    continue
                checked.add(j)
                group.append(j)
                pending.append(j)
        if len(group) == 1:
            accepted.append(candidates[first])
            continue
        # Preserve the full disputed extent without picking a household winner.
        conflict = union_all([footprints[i] for i in group])
        for part, geometry in enumerate(get_parts(conflict)):
            gaps.append({"id": f"conflict-{candidates[first]['slotId']}-{part}", "geometry": mapping(geometry),
                         "issue": "unresolved_row", "reviewRequired": True})
    return accepted, gaps


def archived_households(db, namespace):
    if db is None or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='survey_household_revisions'").fetchone():
        return []
    rows = db.execute("""
            SELECT history.data FROM survey_household_revisions history
            JOIN (SELECT street, max(revision) AS revision FROM survey_household_revisions
                  WHERE namespace=? AND street NOT LIKE 'osm:%' GROUP BY street) latest USING(street, revision)
            WHERE history.namespace=? ORDER BY history.street
            """, (namespace, namespace))
    return [item for row in rows for item in parsed(row[0])["households"]]


def archived_confirmed_plate(record, review=None):
    if review is not None:
        return plate_literal(review.get("literal")) if review.get("status") == "confirmed" else None
    if record and record.get("status") == "verified" and record.get("photos"):
        return plate_literal(str(record.get("number")))
    return None


def saved_outlines(area, start, namespace, *, records=None, review_lookup=None):
    """Read the latest accepted household frames in a selection, or in the full archive."""
    from google_survey_jobs import survey_evidence_db

    result = {"houses": [], "gaps": [], "streets": []}
    if records is None:
        with survey_evidence_db() as db:
            records = archived_households(db, namespace)
    if not records:
        return result

    corrections = outline_corrections()
    rejected = corrections.get("rejectedRows", {})
    footprints = []
    for item in records:
        replacement = corrections["outlines"].get(item["slotId"]) if item.get("street") == corrections["street"] else None
        footprints.append((item, shape(replacement or item["geometry"]), bool(replacement)))
    full_archive = area is None
    if full_archive:
        valid = [polygon for _, polygon, _ in footprints if not polygon.is_empty and polygon.is_valid]
        if not valid:
            return result
        area = box(*total_bounds(valid))
        start = area.representative_point()
    geo = SurveyGeometry(area)
    candidates = []
    disputed = defaultdict(list)
    seen = set()
    for item, footprint, corrected in footprints:
        if footprint.is_empty or not footprint.is_valid or not area.intersects(footprint):
            continue
        if item["rowId"] in rejected:
            disputed[item["rowId"]].append(footprint.intersection(area))
            continue
        if item.get("countBasis") in COUNTED:
            point = position(item["point"])
            if footprint.geom_type != "Polygon" or (not full_archive and not area.covers(point)):
                continue
            key = footprint.normalize().wkb
            if key in seen:
                continue
            visible = footprint
            if not area.covers(footprint):
                parts = [part for part in get_parts(footprint.intersection(area)) if part.geom_type == "Polygon"]
                if not parts:
                    continue
                visible = parts[0] if len(parts) == 1 else MultiPolygon(parts)
            if geo.local(visible).area < 1:
                continue
            seen.add(key)
            anchor = item["point"] if visible.covers(point) else coordinate(visible.representative_point())
            candidates.append({**item, "geometry": mapping(visible), "point": anchor, "frontageReview": corrected})
        elif item.get("status") == "gap":
            for index, part in enumerate(get_parts(footprint.intersection(area))):
                if part.geom_type == "Polygon" and geo.local(part).area >= 1:
                    result["gaps"].append({"id": f"saved-{item['slotId']}-{index}",
                                           "geometry": mapping(part), "issue": "unresolved_row"})

    for row_id, fragments in disputed.items():
        extent = union_all(fragments).convex_hull.intersection(area)
        for index, part in enumerate(get_parts(extent)):
            if part.geom_type == "Polygon" and geo.local(part).area >= 1:
                result["gaps"].append({"id": f"review-{row_id}-{index}", "geometry": mapping(part),
                                       "issue": "unresolved_row", "reviewRequired": True})

    candidates, conflicts = separate_conflicts(candidates, geo)
    result["gaps"].extend(conflicts)
    result["streets"] = sorted({candidate["street"] for candidate in candidates})
    reviews = review_lookup(namespace, [item["slotId"] for item in candidates]) if candidates and review_lookup else {}
    groups = defaultdict(list)
    for item in candidates:
        groups[(item["street"], item["rowId"], item["branch"], item["side"])].append(item)
    ordered_rows = [sorted(row, key=lambda item: item["station"]) for row in groups.values()]
    cursor = geo.local(start)
    while ordered_rows:
        _, index, reverse = min(
            (cursor.distance(geo.local_point(row[end]["point"])), index, end == -1)
            for index, row in enumerate(ordered_rows) for end in (0, -1)
        )
        row = ordered_rows.pop(index)
        if reverse:
            row.reverse()
        for item in row:
            outline = {"id": "saved-" + item["slotId"], "geometry": item["geometry"],
                       "anchor": item["point"], "order": len(result["houses"]) + 1,
                       "confirmedPlate": archived_confirmed_plate(item, reviews.get(item["slotId"]))}
            if full_archive:
                outline["street"] = item["street"]
            if item["frontageReview"]:
                outline["frontageReview"] = True
            result["houses"].append(outline)
        cursor = geo.local_point(row[-1]["point"])
    return result


def drawn_outlines(area, start, dividers):
    _, parts = partition([list(p) for p in area.exterior.coords[:-1]], dividers, area)
    geo = SurveyGeometry(area)
    anchored = [(geometry, shape(geometry).representative_point()) for geometry in parts]
    cursor = geo.local(start)
    if cursor.distance(geo.local(anchored[0][1])) > cursor.distance(geo.local(anchored[-1][1])):
        anchored.reverse()
    return {"houses": [{"id": f"manual-{order}", "order": order, "geometry": geometry,
                        "anchor": coordinate(anchor), "manual": True}
                       for order, (geometry, anchor) in enumerate(anchored, 1)], "gaps": []}
