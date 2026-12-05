"""Estimate numbers from verified addresses and ordered doorways on one street side."""

import re
from itertools import pairwise
from math import cos, hypot, radians

from house_survey_store import parsed, verified_prefix


def direction(line):
    x0, y0 = line.coords[0]
    x1, y1 = line.coords[-1]
    return (x1 - x0) / line.length, (y1 - y0) / line.length


def road_ends(line):
    for distance, sign in ((0, 1), (line.length, -1)):
        end = line.interpolate(distance)
        inside = line.interpolate(distance + sign * min(4, line.length))
        dx, dy = inside.x - end.x, inside.y - end.y
        length = hypot(dx, dy)
        if length > .01:
            yield end, dx / length, dy / length


def continuous_road_end(a, b, gate_a, gate_b):
    # Census windows can end mid-terrace. The inward tangents at a shared
    # street endpoint face away from each other, even if a line is reversed.
    for end_a, ax, ay in road_ends(a):
        for end_b, bx, by in road_ends(b):
            if end_a.distance(end_b) > 1.5 or ax * bx + ay * by > -cos(radians(15)):
                continue
            side_a = ax * (gate_a.y - end_a.y) - ay * (gate_a.x - end_a.x)
            side_b = bx * (gate_b.y - end_b.y) - by * (gate_b.x - end_b.x)
            if side_a * side_b < 0:
                return True
    return False


def same_row(geo, a, b, *, use_parcel_seams=False):
    parcel_a, road_a, front_a, _, station_a = geo.target(a)
    parcel_b, road_b, front_b, _, station_b = geo.target(b)
    ax, ay = direction(front_a)
    bx, by = direction(front_b)
    if abs(ax * bx + ay * by) < cos(radians(26)):
        return False
    middle_a, middle_b = front_a.interpolate(.5, normalized=True), front_b.interpolate(.5, normalized=True)
    street_a, street_b = road_a.interpolate(station_a), road_b.interpolate(station_b)
    same_side = ((middle_a.x - street_a.x) * (middle_b.x - street_b.x) +
                 (middle_a.y - street_a.y) * (middle_b.y - street_b.y)) > 0
    if not same_side:
        return False
    if use_parcel_seams and max(road_a.distance(street_b), road_b.distance(street_a)) > 1.5:
        return (parcel_a.distance(parcel_b) <= .75 and middle_a.distance(middle_b) <= 24
                and continuous_road_end(road_a, road_b, middle_a, middle_b))
    gate_gap = min(4, max(front_a.length, front_b.length) * .45)
    if front_a.distance(front_b) <= gate_gap:
        return True
    # A narrow gate may be several metres from its neighbour's gate on the same terrace.
    # Count adjoining parcels along one road without relaxing the camera's gate-to-gate test.
    return use_parcel_seams and parcel_a.distance(parcel_b) <= .75 and street_a.distance(street_b) <= 24


def sequence_number(literal, *, prefix=False):
    pattern = r"(?:[A-Z]{1,2}[- ]?)?([0-9]{1,8})" if prefix else r"([0-9]{1,8})"
    match = re.fullmatch(pattern, literal, flags=re.I)
    return int(match[1]) if match else None


def number_step(first, last, *, prefix=False):
    a, left, left_mark = first
    b, right, right_mark = last
    start, end = sequence_number(left, prefix=prefix), sequence_number(right, prefix=prefix)
    if (left_mark and right_mark and left_mark != right_mark) or start is None or end is None:
        return None
    step, remainder = divmod(end - start, b - a)
    return step if not remainder and abs(step) in (1, 2) else None


def confirmed_anchors(ordered):
    return [(index, result["plate"], result.get("streetMarking")) for index, (_, result) in enumerate(ordered)
            if result.get("ownershipVerified") and result.get("plate")]


def anchor_evidence(ordered, anchor):
    return {"order": ordered[anchor[0]][0]["seq"], "plate": anchor[1]}


def predict_row(ordered):
    """Repeated photos do not change the number of planned entrances or their order."""
    guesses = {}
    prefixes = {i: visible for i, (_, result) in enumerate(ordered) if (visible := verified_prefix(result))}
    anchors = confirmed_anchors(ordered)
    marked = [anchor for anchor in anchors if anchor[2]]
    conflicting_marks = [(first[0], last[0]) for first, last in pairwise(marked) if first[2] != last[2]]
    # Only use the numeric part of a prefixed plate when plain addresses on this
    # street side independently establish the same progression.
    plain = [a for a in anchors if sequence_number(a[1]) is not None]
    known_steps = {number_step(a, b) for a, b in pairwise(plain)}

    def estimate(i, anchor, step):
        index, literal, _ = anchor
        return sequence_number(literal, prefix=True) + step * (i - index)

    pairs = []
    for first, last in pairwise(anchors):
        step = number_step(first, last)
        if step is None and not conflicting_marks and len(known_steps) == 1 and None not in known_steps:
            candidate = number_step(first, last, prefix=True)
            if candidate in known_steps:
                step = candidate
        if step is not None and any(first[0] < i < last[0] and not str(estimate(i, first, step)).startswith(prefix)
                                    for i, prefix in prefixes.items()):
            step = None
        pairs.append((first, last, step))
    steps = {step for _, _, step in pairs}
    use_whole_segment = len(steps) == 1 and None not in steps and not conflicting_marks

    def propose(i, origin, step, evidence, *, extrapolated):
        home, result = ordered[i]
        candidate = estimate(i, origin, step)
        if result.get("plate") or i in prefixes or candidate <= 0 or result.get("rejectedByReviewer"):
            return
        guesses[home["id"]] = {"plate": str(candidate), "step": step, "extrapolated": extrapolated,
                               "anchors": evidence}

    for first, last, step in pairs:
        if step and not any(left <= first[0] and last[0] <= right for left, right in conflicting_marks):
            evidence = [anchor_evidence(ordered, anchor) for anchor in (first, last)]
            for i in range(first[0] + 1, last[0]):
                propose(i, first, step, evidence, extrapolated=False)
    if use_whole_segment:
        for indexes, (first, last, step) in ((range(anchors[0][0] - 1, -1, -1), pairs[0]),
                (range(anchors[-1][0] + 1, len(ordered)), pairs[-1])):
            evidence = [anchor_evidence(ordered, anchor) for anchor in (first, last)]
            for i in indexes:
                if i in prefixes and not str(estimate(i, first, step)).startswith(prefixes[i]):
                    break
                propose(i, first, step, evidence, extrapolated=True)
    return guesses


def predictions(geo, homes):
    ordered = [(home, parsed(home["target"])) for home in homes]
    # An outline covering another entrance makes the gate count unreliable. The
    # planning geometry already diverts overlaps over one square metre for review.
    footprints = [geo.polygon(target) for _, target in ordered]
    disputed = set()
    for i, (left, right) in enumerate(pairwise(footprints)):
        if left.intersection(right).area > 1:
            disputed.update((i, i + 1))
    rows = []
    previous = None
    street = None
    for index, (home, target) in enumerate(ordered):
        if index in disputed or target.get("issue"):
            previous = None
            continue
        named_street = (target.get("street") or "").casefold()
        if (previous is None or (street and named_street and street != named_street)
                or not same_row(geo, previous, target, use_parcel_seams=True)):
            rows.append([])
            street = None
        street = named_street or street
        result = parsed(home["result"]) or {}
        if "plate_review" in home.keys() and (review := parsed(home["plate_review"])):
            result["ownershipVerified"] = review["action"] in ("correct", "corrected")
            result["plate"] = review.get("literal") if result["ownershipVerified"] else None
            result["rejectedByReviewer"] = review["action"] == "rejected"
        rows[-1].append((home, result))
        previous = target
    return {house: estimate for row in rows for house, estimate in predict_row(row).items()}
