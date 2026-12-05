"""Score sealed frontage predictions against held-out gates and visible divider traces."""

import argparse
import json
import sqlite3
from contextlib import closing
from itertools import pairwise
from pathlib import Path

from house_survey_blind_capture import roads_at
from house_survey_google import Tile
from shapely.geometry import LineString, shape


def gate_matches(road, predictions, reference, tolerance):
    """Order-preserving, one-to-one matches on each side. Prefer the shortest total distance at equal count."""

    def by_side(points, side):
        result = []
        for point in points:
            station, offset = road.project(point)
            if (offset < 0) == side:
                result.append((station, road.geo.local_point(point)))
        return [p for _, p in sorted(result, key=lambda entry: entry[0])]

    distances = []
    for side in (True, False):
        left, right = by_side(predictions, side), by_side(reference, side)
        previous = [(0, 0.0, ()) for _ in range(len(right) + 1)]
        for p in left:
            current = [previous[0]]
            for j, q in enumerate(right, 1):
                distance = p.distance(q)
                options = [previous[j], current[-1]]
                if distance <= tolerance:
                    n, total, pairs = previous[j - 1]
                    options.append((n + 1, total - distance, (*pairs, distance)))
                current.append(max(options, key=lambda score: score[:2]))
            previous = current
        distances.extend(previous[-1][2])
    matches = len(distances)
    return {
        "predicted": len(predictions),
        "reference": len(reference),
        "matched": matches,
        "falsePositive": len(predictions) - matches,
        "missed": len(reference) - matches,
        "within2m": sum(d <= 2 for d in distances),
        "radiusM": tolerance,
    }


def aligned_traces(ring, line):
    """Keep bends on a single side of a polygon together, including across the ring's start."""
    if not line.length:
        raise ValueError("A reference divider needs two different endpoints")
    a, b = line.coords
    ux, uy = (b[0] - a[0]) / line.length, (b[1] - a[1]) / line.length
    edges = []
    for p, q in pairwise(ring):
        dx, dy = q[0] - p[0], q[1] - p[1]
        length = (dx**2 + dy**2) ** 0.5
        if length:
            cosine = (dx * ux + dy * uy) / length
            direction = (1 if cosine > 0 else -1) if abs(cosine) >= 0.86 else 0
            edges.append((p, q, direction))
    # A divider can turn sideways briefly and then continue toward the same
    # end of the property. Keep that bend, including across the ring's start.
    aligned = [i for i, edge in enumerate(edges) if edge[2]]
    if not aligned:
        return
    for first, last in pairwise([*aligned, aligned[0] + len(edges)]):
        direction = edges[first][2]
        if direction == edges[last % len(edges)][2]:
            for between in range(first + 1, last):
                index = between % len(edges)
                p, q, _ = edges[index]
                edges[index] = p, q, direction
    # Start at a corner; otherwise a divider could be cut at the arbitrary first vertex.
    start = next((i for i, edge in enumerate(edges) if edge[2] != edges[i - 1][2]), 0)
    path = []
    last = 0
    for p, q, direction in edges[start:] + edges[:start]:
        if direction != last and path:
            yield LineString(path)
            path = []
        if direction:
            if not path:
                path = [p]
            path.append(q)
        last = direction
    if path:
        yield LineString(path)


def divider_matches(geo, houses, lines):
    """All five points must match one connected divider on one house within 2 m."""
    rings = [list(geo.local(shape(h["geometry"])).exterior.coords) for h in houses]
    candidates = []
    traces = []

    def shared_divider_key(trace):
        trace = trace.simplify(0.01)
        for index, (other, corridor) in enumerate(traces):
            # A shared edge can stop at a different vertex in each footprint.
            # Compare the overlap, allowing for coordinate rounding.
            if trace.intersection(corridor).length >= 0.8 * min(trace.length, other.length):
                return index
        traces.append((trace, trace.buffer(0.02)))
        return len(traces) - 1

    for line in lines:
        samples = [line.interpolate(n / 4, normalized=True) for n in range(5)]
        choices = {}
        for ring in rings:
            for trace in aligned_traces(ring, line):
                if trace.length < 1 or trace.distance(samples[2]) > 2:
                    continue
                distance = max(trace.distance(s) for s in samples)
                if distance <= 2:
                    key = shared_divider_key(trace)
                    choices[key] = min(distance, choices.get(key, distance))
        candidates.append(sorted(choices, key=choices.get))
    used = {}

    def assign(index, visited):
        for key in candidates[index]:
            if key in visited:
                continue
            visited.add(key)
            if key not in used or assign(used[key], visited):
                used[key] = index
                return True
        return False

    for i in range(len(lines)):
        assign(i, set())
    return {"sample": len(lines), "within2m": len(used)}


def score(archive, database, run, street, sample):
    road = roads_at(archive)[street]
    with closing(
        sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        run_state = db.execute("SELECT phase FROM survey_runs WHERE id=?", (run,)).fetchone()
        if run_state is None:
            raise ValueError("Survey ID does not exist")
        if run_state[0] == "partition":
            raise ValueError("Survey frontage census is still in progress")
        homes = [
            json.loads(row[0])
            for row in db.execute(
                "SELECT target FROM survey_houses WHERE run=? ORDER BY seq", (run,)
            )
        ]
    with closing(
        sqlite3.connect(
            (archive / "report/blind-trial.sqlite3").resolve().as_uri()
            + "?mode=ro&immutable=1",
            uri=True,
        )
    ) as db:
        truth = [
            {"lat": lat, "lng": lng}
            for lat, lng in db.execute(
                "SELECT gate_lat,gate_lng FROM gates WHERE street=?", (street,)
            )
        ]
    baseline = json.loads((archive / "outlines" / f"J{street}.json").read_text())[
        "homes"
    ]

    def prior_gate(h):
        middle = LineString(h["frontage"]).interpolate(0.5, normalized=True)
        return {"lng": middle.x, "lat": middle.y}

    prior = [prior_gate(h) for h in baseline if h.get("frontage")]
    gates = [h["gateBoundary"]["point"] for h in homes if h.get("gateBoundary")]
    result = {
        "previous": gate_matches(road, prior, truth, 4),
        "census": gate_matches(road, gates, truth, 4),
    }
    if sample:
        labels = json.loads(sample.read_text())
        tile = Tile(*labels["tileCenter"])
        lines = [
            road.geo.local(
                LineString([tile.point([x / 2, y / 2]), tile.point([u / 2, v / 2])])
            )
            for x, y, u, v in labels[street]
        ]
        result["visibleDividers"] = {
            "previous": divider_matches(road.geo, baseline, lines),
            "census": divider_matches(road.geo, homes, lines),
        }
    return result


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "--archive", type=Path, required=True, help="Frozen Temiang blind trial folder"
    )
    cli.add_argument(
        "--database",
        type=Path,
        required=True,
        help="Completed household survey SQLite file",
    )
    cli.add_argument("--run", required=True)
    cli.add_argument("--street", required=True)
    cli.add_argument("--divider-sample", type=Path)
    args = cli.parse_args()
    print(
        json.dumps(
            score(
                args.archive, args.database, args.run, args.street, args.divider_sample
            ),
            indent=2,
        )
    )
