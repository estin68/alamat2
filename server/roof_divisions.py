"""Locate shared dividers in a road-aligned image of a terrace. All distances are metres."""

from dataclasses import dataclass

import cv2
import numpy as np

from terrace_rhythm import MIN_RUN_METERS, evidence_on_both_halves, repeated_divisions, wall_band

STEP = .25
DEPTHS = np.arange(3., 33., STEP)
CELL_WIDTH = (4., 11.)


def spans(mask):
    edges = np.flatnonzero(np.diff(np.r_[False, mask, False]))
    return zip(edges[::2], edges[1::2], strict=True)


def follow_eave(strength):
    """Track an eave continuously, permitting steps between houses and around bends."""
    nodes = np.unique(np.r_[np.arange(0, strength.shape[1], 6), strength.shape[1] - 1])
    depth = np.arange(len(strength))
    jump = abs(depth[:, None] - depth)
    penalty = np.minimum(13., jump * 1.15)
    value = strength[:, 0]
    history = []
    for x in nodes[1:]:
        choices = value[:, None] - penalty
        source = choices.argmax(axis=0)
        history.append(source)
        value = choices[source, depth] + strength[:, x]
    path = [value.argmax()]
    for source in reversed(history):
        path.append(source[path[-1]])
    return np.interp(np.arange(strength.shape[1]), nodes, path[::-1]).round().astype(int)


def roof_band(strip, back_lane):
    lab = cv2.cvtColor(strip[:, :, :3].copy(), cv2.COLOR_RGB2LAB).astype(np.float32)
    lab = cv2.GaussianBlur(lab, (3, 3), 0)
    scale = np.array([.65, 1., 1.], np.float32)
    depth_edge = np.zeros(strip.shape[:2], np.float32)
    depth_edge[2:-2] = np.linalg.norm((lab[4:] - lab[:-4]) * scale, axis=2)
    edge = cv2.blur(np.minimum(depth_edge, 50), (21, 3))
    distance = DEPTHS[:, None]
    lane_distance = DEPTHS[0] + back_lane * STEP
    front_value = edge - .75 * abs(distance - 7)
    front_value[(DEPTHS < 3.5) | (DEPTHS > 15)] = -100
    front = follow_eave(front_value)
    has_lane = back_lane < len(DEPTHS)
    expected_rear = np.where(has_lane, lane_distance - 1.5, DEPTHS[front] + 17)
    rear_value = edge - np.where(has_lane, 2., .9) * abs(distance - expected_rear)
    rear_value[(distance < DEPTHS[front] + 8) | (distance >= lane_distance)] = -100
    # A smoothed track can interpolate through the rear-lane boundary when
    # that boundary moves by one or two pixels between samples.
    rear = np.minimum(follow_eave(rear_value), back_lane - 1).clip(0, len(DEPTHS) - 1)
    r, g, b = np.moveaxis(strip[:, :, :3].astype(np.float32), 2, 0)
    green = (g > r + 5) & (g > b + 7)
    water = (b > r * 1.4 + 8) & (g > r * 1.35 + 8)
    valid = strip[:, :, 3] >= 250
    material = valid & ~green & ~water & (lab[:, :, 0] > 24)
    return lab * scale, depth_edge, edge, front, rear, material, valid


def divider_evidence(lab, front, rear, material):
    """A shared wall may turn at the ridge. Fit each half to the same middle point."""
    h, width = material.shape
    horizontal = np.zeros((h, width), np.float32)
    for reach, weight in ((1, 1.), (3, .72)):
        contrast = np.linalg.norm(lab[:, 2 * reach:] - lab[:, :-2 * reach], axis=2)
        horizontal[:, reach:-reach] = np.maximum(horizontal[:, reach:-reach], weight * contrast)
    horizontal *= material
    horizontal = np.minimum(horizontal, 65.)
    columns = np.arange(width, dtype=np.float32)
    fraction = np.linspace(.04, .96, 44, dtype=np.float32)[:, None]
    height = (rear - front).astype(np.float32)
    y = (front + fraction * height).astype(np.float32)
    slopes = np.array([-.40, -.24, -.12, 0., .12, .24, .40])
    scores, end_scores = [], []
    for lean in slopes:
        x = (columns + lean * (fraction - .5) * height).astype(np.float32)
        sample = cv2.remap(horizontal, x, y, cv2.INTER_LINEAR)
        # A short edge confined to one porch has weak support at other depths.
        a, b, c, d = (part.mean(axis=0) for part in np.split(sample, 4))
        halves = [(.45 * np.minimum(u, v) + .55 * np.maximum(u, v)) / (1 + .55 * abs(lean))
                  for u, v in ((a, b), (c, d))]
        scores.append(halves)
        end_scores.append((a, d))
    scores = np.stack(scores)
    # Use the orientation of nearby walls to read the porch and back eave.
    # Maximising over all angles at a weak ridge would pull it onto the next roof.
    indices = []
    for side in range(2):
        voted = cv2.GaussianBlur(scores[:, side], (0, 1), 13)
        indices.append((scores[:, side] + 2 * voted).argmax(axis=0))
    cols = np.arange(width)
    near, far = (scores[indices[i], i, cols] for i in range(2))
    score = .55 * np.minimum(near, far) + .45 * np.maximum(near, far)
    end_scores = np.stack(end_scores)
    sides = np.stack((end_scores[indices[0], 0, cols], end_scores[indices[1], 1, cols]))
    readable = evidence_on_both_halves(sides, 2.3, .65)
    return score, sides.max(axis=0), slopes[indices[0]], slopes[indices[1]], readable


def eave_breaks(depth_edge, profile):
    """Measure a porch or extension step on either side of a possible wall."""
    columns = np.arange(len(profile))
    offsets = np.arange(-6, 7)[:, None]
    levels = np.clip(profile + offsets, 0, len(DEPTHS) - 1)
    gradient = depth_edge[levels, columns]
    weights = gradient ** 2
    depth = (weights * levels).sum(axis=0) / np.maximum(weights.sum(axis=0), .01)
    depth = cv2.blur(depth[None, :], (5, 1))[0]
    a, b = np.maximum(columns - 4, 0), np.minimum(columns + 4, len(profile) - 1)
    strength = np.minimum(gradient.max(axis=0)[a], gradient.max(axis=0)[b])
    return np.minimum(12., abs(depth[a] - depth[b]) * STEP * 8) * np.minimum(1., strength / 16)


def local_pitch(positions, weights):
    """Estimate the spacing from recurring strong dividers, including pairs of houses."""
    widths = np.arange(CELL_WIDTH[0], CELL_WIDTH[1] + STEP, STEP)
    votes = np.zeros(len(widths))
    for i in range(len(positions) - 1):
        d = (positions[i + 1] - positions[i]) * STEP
        multiples = np.clip(np.rint(d / widths), 1, 3)
        error = (d - multiples * widths) / (.55 * np.sqrt(multiples))
        votes += min(weights[i:i + 2]) * np.exp(-.5 * error ** 2) / np.sqrt(multiples)
    return widths[votes.argmax()] if len(positions) >= 3 else np.mean(CELL_WIDTH)


def row_rhythm(first, last, core, ends):
    """Find a locally repeating phase in measured walls. A grid alone cannot supply an edge."""
    peaks = np.flatnonzero(core == cv2.dilate(core[None, :], np.ones((1, 11), np.uint8))[0])
    peaks = peaks[(peaks >= first) & (peaks <= last) & (core[peaks] >= 5)]
    periods = np.arange(CELL_WIDTH[0], CELL_WIDTH[1] + STEP / 2, STEP / 2) / STEP
    signal = cv2.dilate((.65 * core + .35 * ends)[None, :], np.ones((1, 5), np.uint8))[0]
    fits = []
    for station in range(first, last + 1, round(25 / STEP)):
        lo, hi = max(first, station - round(38 / STEP)), min(last, station + round(38 / STEP))
        x = peaks[(peaks >= lo) & (peaks <= hi)]
        if len(x) < 4:
            continue
        weight = np.minimum(core[x], np.quantile(core[x], .85)) ** 2
        angles = np.exp(2j * np.pi * (x - lo) / periods[:, None]) @ weight / weight.sum()
        centers = lo + periods * ((np.angle(angles) / (2 * np.pi)) % 1.)
        candidates = []
        for period, phase, agreement in zip(periods, centers, abs(angles), strict=True):
            slots = np.arange(phase, hi + 1, period)
            if len(slots) < 3:
                continue
            readability = np.mean(np.minimum(1., signal[np.rint(slots).astype(int).clip(lo, hi)] / 12.))
            candidates.append((agreement + .38 * readability, agreement, period, phase))
        if candidates:
            _, agreement, period, phase = max(candidates)
            if agreement >= .45:
                fits.append((station, period, phase, float(agreement)))
    return fits


def split_run(first, last, scores, ends, readable):
    """Choose one ordered path through competing dividers. Gaps carry no house count."""
    combined = .65 * scores + .35 * ends
    signal = combined[first:last + 1]
    searchable = np.where(readable[first:last + 1], signal, 0.)
    peaks = np.flatnonzero((searchable == cv2.dilate(searchable[None, :], np.ones((1, 7), np.uint8))[0])
                           & (searchable > 3.5)) + first
    evidence = {}
    for x in peaks:
        window = combined[max(first, x - 15):min(last, x + 15) + 1]
        floor = float(np.quantile(window, .35))
        prominence = combined[x] - floor
        if prominence > .75:
            evidence[int(x)] = min(3., .65 * prominence / max(2., floor * .5) + .35 * scores[x] / 9.)
    anchors = []
    for x in sorted(evidence, key=lambda p: -evidence[p]):
        if evidence[x] >= .85 and all(abs(x - p) * STEP >= CELL_WIDTH[0] for p in anchors):
            anchors.append(x)
    anchors.sort()
    fits = row_rhythm(first, last, scores, ends)
    # Recover a weak porch seam only when the image has a local maximum
    # in its predicted neighborhood. Missing evidence leaves a gap.
    for station, period, phase, agreement in fits:
        lo, hi = max(first, station - 50), min(last, station + 50)
        for k in range(int(np.ceil((lo - phase) / period)), int(np.floor((hi - phase) / period)) + 1):
            center = phase + k * period
            a, b = max(lo, round(center - .16 * period)), min(hi, round(center + .16 * period))
            if b - a < 2:
                continue
            p = a + int(np.where(readable[a:b + 1], combined[a:b + 1], 0.).argmax())
            local = combined[max(first, p - 9):min(last, p + 9) + 1]
            if a < p < b and readable[p] and combined[p] >= max(4., 1.12 * np.median(local)):
                evidence[p] = max(evidence.get(p, 0.), .6 + .65 * agreement)
    for i, (left, right) in enumerate(zip(anchors, anchors[1:])):
        neighborhood = anchors[max(0, i - 4):i + 6]
        pitch = local_pitch(neighborhood, [evidence[p] for p in neighborhood])
        width = (right - left) * STEP
        count = round(width / pitch)
        if count not in (2, 3) or abs(width / count - pitch) > 1.25:
            continue
        for part in range(1, count):
            target = left + (right - left) * part / count
            options = [p for p in evidence if abs(p - target) * STEP <= 1.4]
            # A continuous main roof can hide the wall while the two porch
            # covers still meet at a visible edge inside this bracket.
            low, high = int(np.ceil(target - 1.4 / STEP)), int(np.floor(target + 1.4 / STEP))
            p = low + int(np.where(readable[low:high + 1], ends[low:high + 1], 0.).argmax())
            floor = np.median(ends[max(left, p - 10):min(right, p + 11)])
            if low < p < high and readable[p] and ends[p] >= max(6., 1.25 * floor):
                evidence[p] = max(evidence.get(p, 0.), min(1., (ends[p] - floor) / max(3., floor)))
                options.append(p)
            if options:
                best = max(options, key=lambda p: evidence[p] - .13 * STEP * abs(p - target))
                evidence[best] += .50
    candidates = sorted(evidence)
    weights = [evidence[p] for p in candidates]
    if len(candidates) < 2:
        return []
    n = len(candidates)
    # Estimate the rhythm locally; corner lots and extensions can change the spacing.
    expected = []
    for x in candidates:
        nearby = [p for p in anchors if abs(p - x) * STEP <= 38.]
        pitch = local_pitch(nearby, [evidence[p] for p in nearby])
        if fits:
            station, period, phase, agreement = min(fits, key=lambda f: abs(f[0] - x))
            if abs(station - x) * STEP <= 25:
                pitch += agreement * (period * STEP - pitch)
                residual = abs((x - phase + period / 2) % period - period / 2) / period
                weights[len(expected)] += agreement * (.42 - 1.65 * residual)
        expected.append(pitch)
    value, prev, house, prior_width = np.zeros(n), np.full(n, -1), np.zeros(n, bool), np.zeros(n)
    next_gap, best_gap = 0, -1
    for j in range(1, n):
        # A short jump between two nearby peaks would give the same party wall
        # two different positions. A new chain can start after a genuine gap.
        while (candidates[j] - candidates[next_gap]) * STEP >= CELL_WIDTH[0]:
            if best_gap < 0 or value[next_gap] > value[best_gap]:
                best_gap = next_gap
            next_gap += 1
        if best_gap >= 0 and value[best_gap] > 2:
            value[j], prev[j] = value[best_gap] - 2, best_gap
        for i in range(j - 1, -1, -1):
            width = (candidates[j] - candidates[i]) * STEP
            if width < CELL_WIDTH[0]:
                continue
            if width > CELL_WIDTH[1]:
                break
            pitch = (expected[i] + expected[j]) / 2
            support = .6 * min(weights[i], weights[j]) + .4 * max(weights[i], weights[j])
            fit = 1.5 * abs(np.log(width / pitch))
            if house[i]:
                fit += .65 * abs(np.log(width / prior_width[i]))
            gain = pitch * (min(1.65, support) - .30 - fit + (.24 if house[i] else 0.))
            if gain > 0 and value[i] + gain > value[j]:
                value[j], prev[j], house[j], prior_width[j] = value[i] + gain, i, True, width
    intervals = []
    j = int(value.argmax())
    while prev[j] >= 0:
        i = prev[j]
        if house[j]:
            intervals.append((candidates[i], candidates[j], min(weights[i], weights[j])))
        j = i
    return intervals[::-1]


@dataclass(frozen=True)
class RoofOpening:
    left: int
    right: int
    support: float
    neighbors: tuple[tuple[int, int], ...]
    terminal: int | None


def complete_openings(first, last, choices, junction_ends, readable, eaves, roof_cover):
    """Recover a single visible roof between measured walls or beside a mapped junction."""
    additions = []

    def add(left, right, neighbors, terminal=None):
        width = (right - left) * STEP
        if not CELL_WIDTH[0] <= width <= CELL_WIDTH[1]:
            return
        usual_width = np.median([(end - start) * STEP for start, end, _ in neighbors])
        if width > 1.18 * usual_width:
            return
        columns = slice(left, right + 1)
        # Use the raw eave response at each station. Along-road smoothing
        # can carry a neighbor's eaves across a narrow driveway.
        if (eaves[columns] >= 9).mean() >= .8 and (roof_cover[columns] >= .86).all():
            additions.append(RoofOpening(left, right, .60 * min(strength for _, _, strength in neighbors),
                                         tuple((start, end) for start, end, _ in neighbors), terminal))

    for before, after in zip(choices, choices[1:]):
        left, right = before[1], after[0]
        if readable[left] and readable[right]:
            add(left, right, (before, after))

    if len(choices) >= 3:
        ends = ((choices[:3], first, choices[0][0], first),
                (choices[-3:], choices[-1][1], last, last))
        for junction, (neighbors, left, right, terminal) in zip(junction_ends, ends, strict=True):
            if not junction:
                continue
            if any(a[1] != b[0] for a, b in zip(neighbors, neighbors[1:])):
                continue
            add(left, right, neighbors, terminal)
    return additions


def junction_cuts_roof(column, strip_end, front, rear, road_pixels):
    """The side road must reach through the roof's depth at the row boundary."""
    if road_pixels is None or abs(column - strip_end) * STEP > 4.:
        return False
    outside = slice(max(0, column - 2), column) if strip_end == 0 else slice(column + 1, column + 3)
    blocked_depth = road_pixels[front[column]:rear[column] + 1, outside]
    return bool(blocked_depth.shape[0] and blocked_depth.shape[1] == 2
                and (blocked_depth.mean(axis=0) >= .75).all())


def measured_outer_wall(strip, front, rear, inner, expected, limits):
    """Fit a roof-side edge to sustained contrast through the body of a corner roof."""
    rows = np.arange(front[inner], rear[inner] + 1)
    margin = max(1, len(rows) // 8)
    rows = rows[margin:-margin]
    if len(rows) < 16:
        return None
    height = rear[inner] - front[inner]
    relative_depth = rows - (front[inner] + rear[inner]) / 2
    lab = cv2.cvtColor(strip[:, :, :3].copy(), cv2.COLOR_RGB2LAB).astype(np.float32)
    lab[:, :, 0] *= .65
    offsets = np.arange(2, 6)
    best = None
    for column in range(max(0, limits[0]), min(len(front), limits[1] + 1)):
        for slope in (-.12, -.06, 0., .06, .12):
            edge = np.rint(column + slope * relative_depth).astype(int)
            left, right = edge[:, None] - offsets, edge[:, None] + offsets
            if left.min() < 0 or right.max() >= len(front):
                continue
            if (strip[rows[:, None], np.column_stack((left, right)), 3] < 250).any():
                continue
            change = np.linalg.norm(lab[rows[:, None], left].mean(axis=1) - lab[rows[:, None], right].mean(axis=1), axis=1)
            if (change >= 10).mean() < .6 or np.median(change) < 12:
                continue
            score = np.median(change) - .45 * abs(column - expected) * STEP - abs(slope) * height * .14
            if best is None or score > best[0]:
                best = score, column, slope
    return best[1:] if best else None


def corner_eave(strip, front, inner, outer):
    """Continue the visible eave where the corner's tree canopy obscures it."""
    direction = 1 if outer > inner else -1
    columns = np.arange(inner, outer + direction, direction)
    visible = max(3, len(columns) // 2)
    level = int(np.median(front[columns[:visible]]))
    corrected = front.copy()
    for column in columns[visible:]:
        if (level - front[column]) * STEP < 1:
            continue
        colors = strip[front[column]:level + 4, column, :3].astype(np.int16)
        foliage = (colors[:, 1] > colors[:, 0] + 5) & (colors[:, 1] > colors[:, 2] + 7)
        if foliage.mean() >= .2:
            corrected[column] = level
    return corrected


def analyse_strip(strip, back_lane, building, *, junction_ends=(False, False), road_pixels=None):
    """Return visible roof spans, coherent divisions, and the measured eaves and wall slopes."""
    lab, depth_edge, edge, front, rear, material, valid = roof_band(strip, back_lane)
    safe = cv2.erode(valid.astype(np.uint8), np.ones((3, 7), np.uint8)) > 0
    score, ends, lean_front, lean_rear, readable = divider_evidence(lab, front, rear, material & safe)
    cols = np.arange(len(front))
    half = (rear - front) / 2
    front_x = np.clip(np.rint(cols - half * lean_front).astype(int), 0, len(front) - 1)
    rear_x = np.clip(np.rint(cols + half * lean_rear).astype(int), 0, len(front) - 1)
    steps = np.maximum(eave_breaks(depth_edge, front)[front_x], eave_breaks(depth_edge, rear)[rear_x])
    ends += .55 * np.minimum(steps, ends)
    roof = (np.arange(len(DEPTHS))[:, None] >= front) & (np.arange(len(DEPTHS))[:, None] <= rear)
    depth = np.maximum(1, roof.sum(axis=0))
    def fraction(mask):
        return (roof & mask).sum(axis=0) / depth
    texture = (depth_edge * roof).sum(axis=0) / depth
    eaves = np.minimum(edge[front, cols], edge[rear, cols])
    offsets = np.arange(-4, 5)[:, None]
    raw_eaves = np.minimum(*[depth_edge[(profile + offsets).clip(0, len(DEPTHS) - 1), cols].max(axis=0)
                             for profile in (front, rear)])
    mapped = fraction(building)
    nearby_divider = cv2.dilate((score > 9.)[None, :].astype(np.uint8), np.ones((1, 35), np.uint8))[0] > 0
    evidence = (mapped >= .12) | ((eaves >= 4) & ((texture >= 3.) | nearby_divider))
    roof_cover = fraction(material)
    usable = (roof_cover >= .66) & (fraction(valid) >= .96) & (depth * STEP >= 8)
    active = (usable & evidence).astype(np.uint8)[None, :]
    # Bridge a partial tree crown or covered porch. Missing pixels and road
    # crossings are applied again below, so a bridge cannot cross either one.
    active = cv2.morphologyEx(active, cv2.MORPH_CLOSE, np.ones((1, 17), np.uint8))[0].astype(bool)
    active &= (fraction(valid) >= .96) & (rear < back_lane) & (depth * STEP >= 8)
    rows = []
    band = None
    for first, stop in spans(active):
        if (stop - first) * STEP < CELL_WIDTH[0]:
            continue
        choices = split_run(first, stop - 1, score, ends, readable)
        starts = {left for left, _, _ in choices}
        stops = {right for _, right, _ in choices}
        choices = [(left, right, support) for left, right, support in choices
                   if left in stops or right in starts or mapped[left:right].mean() >= .12]
        if (stop - first) * STEP >= MIN_RUN_METERS:
            if band is None:
                band = wall_band(lab, material & safe, front, rear)
            repeated = repeated_divisions(band, front, rear, first, stop, STEP, CELL_WIDTH)
            if repeated:
                # The periodic fits may leave gaps. Preserve independent
                # local detections while reserving each occupied interval.
                occupied = [(left.column, right.column) for left, right in repeated]
                partitions = sorted({column for interval in occupied for column in interval})

                def align(column):
                    nearest = min(partitions, key=lambda boundary: abs(column - boundary))
                    return nearest if abs(column - nearest) * STEP <= .5 else column

                aligned = [(align(left), align(right), support) for left, right, support in choices]
                choices = [(left, right, support) for left, right, support in aligned
                           if (right - left) * STEP >= CELL_WIDTH[0]
                           and all(right <= start or left >= end for start, end in occupied)]
                for left, right in repeated:
                    choices.append((left.column, right.column, min(left.signal, right.signal)))
                    for wall in (left, right):
                        lean_front[wall.column] = wall.near_slope
                        lean_rear[wall.column] = wall.far_slope
                choices.sort()
        verified_junctions = (
            junction_ends[0] and junction_cuts_roof(first, 0, front, rear, road_pixels),
            junction_ends[1] and junction_cuts_roof(stop - 1, len(front) - 1, front, rear, road_pixels),
        )
        openings = complete_openings(first, stop - 1, choices, verified_junctions, readable, raw_eaves, roof_cover)
        for opening in openings:
            if opening.terminal is not None:
                # The last unobstructed cross-section follows the road gap.
                lean_front[opening.terminal] = lean_rear[opening.terminal] = 0
        # Isolated marks in open areas need an independent mapped roof as support.
        if not choices and not (mapped[first:stop].mean() >= .12
                                or (stop - first) * STEP >= 2 * CELL_WIDTH[0] and eaves[first:stop].mean() >= 9):
            continue
        rows.append((first, stop - 1, choices, openings))
    return rows, front, rear, lean_front, lean_rear
