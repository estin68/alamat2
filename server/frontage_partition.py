"""Split a user-drawn row into editable frontage outlines."""

import json
import sqlite3
from contextlib import closing
from uuid import UUID

from shapely import coverage_is_valid, transform
from shapely.geometry import LineString, MultiLineString, Point, Polygon, mapping, shape
from shapely.ops import nearest_points, split, unary_union

from facade_index import project_road

ROUTE = "/api/addresses/frontage-partition"
MIN_HOUSE_AREA = 16
SNAP_METERS = 3


class PartitionError(ValueError):
    pass


def points(value, minimum, maximum):
    if not isinstance(value, list) or not minimum <= len(value) <= maximum or any(
        not isinstance(pair, list) or len(pair) != 2
        or type(pair[0]) not in (int, float) or type(pair[1]) not in (int, float)
        or not (-180 <= pair[0] <= 180 and -90 <= pair[1] <= 90)
        for pair in value
    ):
        raise PartitionError("Invalid divider coordinates. Draw the divider again.")
    return value


def edge_crossing(line, row):
    start, end = Point(line[0]), Point(line[-1])
    edge = row.boundary
    if max(edge.distance(start), edge.distance(end)) > SNAP_METERS:
        raise PartitionError("Place both ends of the divider near the outer edges of the row.")
    vertices = [nearest_points(edge, start)[0].coords[0], *line[1:-1], nearest_points(edge, end)[0].coords[0]]
    cut = LineString(vertices)
    if not cut.is_simple or cut.length < 2 or not row.buffer(.01).covers(cut):
        raise PartitionError("Keep the divider inside the row and connect its two outer edges.")

    def extend(a, b):
        length = Point(a).distance(Point(b))
        if length < .1:
            raise PartitionError("Two divider points are too close together. Move one slightly.")
        return tuple(first + .1 * (first - second) / length for first, second in zip(a, b, strict=True))

    return LineString([extend(vertices[0], vertices[1]), *vertices[1:-1],
                       extend(vertices[-1], vertices[-2])])


def partition(vertices, dividers, boundary):
    outline = Polygon(points(vertices, 3, 1000))
    if outline.is_empty or not outline.is_valid or not boundary.buffer(1e-10).covers(outline):
        raise PartitionError("Draw an area along the outer edges of one row of homes inside the red boundary.")
    _, project, coordinate, _ = project_road(MultiLineString([outline.exterior]), [])

    def project_shape(geometry):
        return transform(geometry, project, interleaved=False)

    def unproject(x, y):
        origin, unit = coordinate(Point(0, 0)), coordinate(Point(1, 1))
        return origin["lng"] + x * (unit["lng"] - origin["lng"]), origin["lat"] + y * (unit["lat"] - origin["lat"])

    if not isinstance(dividers, list) or not 1 <= len(dividers) <= 100:
        raise PartitionError("Draw at least one valid divider.")
    row = project_shape(outline)
    parts = [row]
    cuts = []
    for coordinates in dividers:
        line = project_shape(LineString(points(coordinates, 2, 64)))
        cut = edge_crossing(list(line.coords), row)
        if any(cut.intersects(previous) for previous in cuts):
            raise PartitionError("The dividers cross. Adjust them along the shared boundaries between homes.")
        try:
            divided = [piece for part in parts for piece in split(part, cut).geoms]
        except ValueError:
            raise PartitionError("Move the divider inside the row of homes.") from None
        if len(divided) != len(parts) + 1 or any(piece.area < MIN_HOUSE_AREA for piece in divided):
            raise PartitionError("This line does not create a complete home outline. Adjust its ends or corners.")
        parts, cuts = divided, [*cuts, cut]
    if not coverage_is_valid(parts) or row.symmetric_difference(unary_union(parts)).area > .01:
        raise PartitionError("The dividers create overlaps or gaps. Adjust them.")
    axis = max(zip(row.minimum_rotated_rectangle.exterior.coords, row.minimum_rotated_rectangle.exterior.coords[1:]),
               key=lambda edge: Point(edge[0]).distance(Point(edge[1])))
    baseline = LineString(axis)
    parts.sort(key=lambda part: baseline.project(part.representative_point()))
    return mapping(outline), [mapping(transform(part, unproject, interleaved=False)) for part in parts]


def saved_partitions(path, street=None):
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='frontage_partitions' AND type='table'").fetchone():
            return []
        query = "SELECT data FROM frontage_partitions"
        return [json.loads(row[0]) for row in db.execute(
            query if street is None else query + " WHERE street=?", () if street is None else (street,)
        )]


def partition_request(payload, path, boundary, roads, protected):
    if not isinstance(payload, dict) or payload.get("operation") not in ("preview", "save"):
        raise PartitionError("Choose Preview or Save.")
    vertices, dividers, street = (payload.get(key) for key in ("vertices", "dividers", "street"))
    if street is not None and (not isinstance(street, str) or street not in roads):
        raise PartitionError("The street changed. Search again.")
    outline, parts = partition(vertices, dividers, boundary)
    if payload["operation"] == "preview":
        return {"parts": parts}
    try:
        identity = str(UUID(payload.get("id")))
    except (ValueError, AttributeError, TypeError):
        raise PartitionError("Invalid divider record. Draw the dividers again.") from None
    revision = payload.get("revision")
    if type(revision) is not int or not 0 <= revision < 2**31:
        raise PartitionError("Invalid divider record. Search again.")
    geometry = shape(outline)
    if street and min(geometry.distance(shape(item["geometry"])) for item in roads[street]) * 111_320 > 30:
        raise PartitionError("This row is too far from the selected street. Search for the matching street.")
    if any(geometry.intersection(footprint).area * 111_320 ** 2 > .5 for footprint in protected()):
        raise PartitionError("Keep new dividers clear of verified outlines before saving.")
    data = {"id": identity, "revision": revision + 1, "street": street,
            "outline": outline, "vertices": vertices, "dividers": dividers, "parts": parts}
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS frontage_partitions (id TEXT PRIMARY KEY, street TEXT, revision INTEGER, data TEXT)")
        for old_id, old_revision, raw in db.execute("SELECT id, revision, data FROM frontage_partitions"):
            if old_id == identity:
                if old_revision != revision:
                    raise PartitionError("The dividers changed. Search again before editing them.")
            elif geometry.intersection(shape(json.loads(raw)["outline"])).area * 111_320 ** 2 > .5:
                raise PartitionError("This area overlaps another saved row. Adjust its outline.")
        if revision and not db.execute("SELECT 1 FROM frontage_partitions WHERE id=?", (identity,)).fetchone():
            raise PartitionError("The saved divider record changed. Search again.")
        db.execute("""INSERT INTO frontage_partitions VALUES (?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET street=excluded.street, revision=excluded.revision, data=excluded.data""",
                   (identity, street, revision + 1, json.dumps(data)))
    return {"parts": parts, "saved": data}
