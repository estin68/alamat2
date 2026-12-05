"""Estimate party-wall spacing and alignment across a visible terrace row."""

from dataclasses import dataclass
from functools import lru_cache

import cv2
import numpy as np

FRACTIONS = np.linspace(.06, .94, 36, dtype=np.float32)
MIN_RUN_METERS = 24
FIT_WINDOW_METERS = 50


@dataclass(frozen=True)
class Rhythm:
    period: float
    phase: float
    strength: float
    consistency: float
    offsets: np.ndarray


@dataclass(frozen=True)
class Wall:
    column: int
    signal: float
    near_slope: float
    far_slope: float


@dataclass(frozen=True)
class WallCandidate:
    wall: Wall
    period: float
    weight: float
    visible: bool


def compatible_periods(a, b):
    return abs(a - b) <= .22 * max(a, b)


def evidence_on_both_halves(sides, minimum, prominence):
    """Check for a local edge in two separated roof bands, with one pixel of tolerance."""
    local = cv2.blur(sides, (19, 1))
    edge = cv2.dilate(sides, np.ones((1, 3), np.uint8))
    return ((edge >= minimum) & (edge >= local + prominence)).all(axis=0)


def wall_band(lab, material, front, rear):
    """Flatten the roof between smoothed eaves and retain vertical colour edges and narrow ridges."""
    contrast = np.zeros(lab.shape[:2], np.float32)
    for radius, weight in ((1, 1.), (3, .65)):
        if lab.shape[1] <= 2 * radius:
            continue
        window = contrast[:, radius:-radius]
        difference = np.linalg.norm(lab[:, 2 * radius:] - lab[:, :-2 * radius], axis=2)
        np.maximum(window, weight * difference, out=window)
    lightness = lab[:, :, 0]
    center = lightness[:, 3:-3]
    left, right = lightness[:, :-6], lightness[:, 6:]
    ridge = np.maximum(center - np.maximum(left, right), np.minimum(left, right) - center)
    contrast[:, 3:-3] += 1.45 * np.maximum(0, ridge)
    edges = cv2.GaussianBlur(np.minimum(contrast, 52.), (3, 3), .7)
    edges *= cv2.erode(material.astype(np.uint8), np.ones((1, 5), np.uint8))
    edges = np.minimum(edges / np.maximum(cv2.blur(edges, (43, 3)) + 2.5, 5), 5)
    # Estimate the common wall orientation without letting porch extensions
    # at individual houses displace the roof's ridge depth.
    near, far = [cv2.GaussianBlur(profile.astype(np.float32)[None, :], (0, 1), 10)[0]
                 for profile in (front, rear)]
    depths = near + FRACTIONS[:, None] * (far - near)
    columns = np.broadcast_to(np.arange(edges.shape[1], dtype=np.float32), depths.shape).copy()
    return cv2.remap(edges, columns, depths, cv2.INTER_LINEAR)


@lru_cache(maxsize=8)
def oscillators(count, step, widths):
    periods = np.arange(widths[0] + .25, widths[1] - .25, .05, dtype=np.float32) / step
    centered = np.arange(count, dtype=np.float32) - (count - 1) / 2
    taper = (np.hanning(count) ** .67).astype(np.float32)
    waves = np.exp(-2j * np.pi * centered[:, None] / periods).astype(np.complex64)
    return periods, taper, waves


def detect_rhythm(band, start, stop, step, widths):
    """Use the same periodic pattern at multiple depths of the roof."""
    evidence = band[:, start:stop]
    count = stop - start
    periods, taper, waves = oscillators(count, step, widths)
    response = ((evidence - evidence.mean(axis=1, keepdims=True)) * taper) @ waves / taper.sum()
    local = (cv2.GaussianBlur(np.ascontiguousarray(response.real), (1, 9), 2.3)
             + 1j * cv2.GaussianBlur(np.ascontiguousarray(response.imag), (1, 9), 2.3))
    weights = .60 + .55 * np.exp(-.5 * ((FRACTIONS - .55) / .22) ** 2)
    pooled = abs(np.average(response, axis=0, weights=weights))
    scores = .48 * np.average(abs(local), axis=0, weights=weights) + .52 * pooled
    # Rooftop vents can repeat at very regular intervals. Party walls must
    # leave a signal in separated bands on both halves of the roof.
    near_support = abs(local[FRACTIONS <= .43]).mean(axis=0)
    far_support = abs(local[FRACTIONS >= .57]).mean(axis=0)
    scores[np.minimum(near_support, far_support) < np.maximum(.035, .30 * scores)] = 0
    best = scores.argmax()
    period = float(periods[best])
    series = response[:, best]
    consistency = float(pooled[best] / max(1e-6, np.average(abs(series), weights=weights)))
    smooth = (cv2.GaussianBlur(series.real.copy(), (1, 11), 2.7).ravel()
              + 1j * cv2.GaussianBlur(series.imag.copy(), (1, 11), 2.7).ravel())
    mid_angle = np.angle(series[12:26].mean())
    mid = -mid_angle / (2 * np.pi) * period
    phase = (start + (count - 1) / 2 + mid) % period
    offsets = -np.angle(smooth * np.exp(-1j * mid_angle)) / (2 * np.pi) * period
    return Rhythm(period, phase, float(scores[best]), consistency, offsets)


def wall_profile(rhythm, band):
    """Estimate one gentle wall profile from the repeated edges of neighboring houses."""
    midpoint = np.interp(.50, FRACTIONS, rhythm.offsets)
    near, far = np.clip([np.median(rhythm.offsets[:7]) - midpoint,
                        np.median(rhythm.offsets[-8:-2]) - midpoint],
                       -.22 * rhythm.period, .22 * rhythm.period)
    linear = np.interp(FRACTIONS, [.08, .5, .90], [near, 0, far])
    columns = np.arange(band.shape[1], dtype=np.float32)
    depths = np.broadcast_to(np.arange(len(FRACTIONS), dtype=np.float32)[:, None], band.shape).copy()
    aligned = cv2.remap(band, (columns + linear[:, None]).astype(np.float32), depths, cv2.INTER_LINEAR)
    center = (FRACTIONS >= .22) & (FRACTIONS <= .75)
    energy = .64 * aligned[center].mean(axis=0) + .36 * aligned.mean(axis=0)
    sides = np.stack([aligned[section].mean(axis=0)
                      for section in (FRACTIONS <= .40, FRACTIONS >= .60)])
    readable = evidence_on_both_halves(sides, .43, .07)
    return rhythm.phase + midpoint, float(near), float(far), energy, readable


def measured_walls(band, front, rear, first, stop, step, widths):
    width = (stop - first) * step
    if width < MIN_RUN_METERS:
        return []
    windows = []
    if width <= 130:
        windows.append((first, stop))
    if width > FIT_WINDOW_METERS + 3:
        window = round(FIT_WINDOW_METERS / step)
        starts = {*range(first, stop - window, round(17 / step)), stop - window}
        windows.extend((start, start + window) for start in sorted(starts))
    candidates = []
    for a, b in windows:
        rhythm = detect_rhythm(band, a, b, step, widths)
        if rhythm.strength < .15 or rhythm.consistency < (.52 if rhythm.strength >= .20 else .63):
            continue
        phase, near, far, energy, readable = wall_profile(rhythm, band)
        period = rhythm.period
        shift = max(2, int(period * .20))
        start = int(np.ceil((a - shift - phase) / period))
        end = int(np.floor((b - 1 + shift - phase) / period))
        for n in range(start, end + 1):
            expected = phase + n * period
            lo = max(first, round(expected) - shift)
            hi = min(stop - 1, round(expected) + shift)
            if lo > hi:
                continue
            columns = np.arange(lo, hi + 1)
            reward = energy[lo:hi + 1] + .16 * readable[lo:hi + 1] - .48 * ((columns - expected) / shift) ** 2
            column = int(lo + reward.argmax())
            amplitude = float(energy[column])
            median = np.median(energy[max(first, column - 9):min(stop, column + 10)])
            prominence = max(0., amplitude - median)
            signal = rhythm.strength * 3 + .22 * min(2.2, amplitude) + .22 * min(.9, prominence)
            if hi != lo and abs(column - expected) > shift * .85:
                signal -= .12
            visible = readable[column] and amplitude >= .85 and (prominence >= .10 or amplitude >= 1.12)
            if not visible:
                column = int(np.clip(round(expected), first, stop - 1))
                signal -= .27
            depth = rear[column] - front[column]
            if depth * step < 10:
                continue
            weight = (signal + .18 * min(1, (b - a) * step / 76)
                      - .10 * abs(column - (a + b - 1) / 2) / max(1, (b - a) / 2))
            wall = Wall(column, float(signal), -2 * near / depth, 2 * far / depth)
            candidates.append(WallCandidate(wall, period, float(weight), visible))
    distinct = []
    for item in sorted(candidates, key=lambda candidate: -candidate.weight):
        # Two fits can agree on a visible wall and disagree on its neighbors.
        # Keep both pitches until the path through the row can distinguish them.
        peers = (other for other in distinct if compatible_periods(item.period, other.period))
        if all(abs(item.wall.column - other.wall.column) >= .18 * min(item.period, other.period) for other in peers):
            distinct.append(item)
    return sorted(distinct, key=lambda item: item.wall.column)


def repeated_divisions(band, front, rear, first, stop, step, widths):
    """Link locally supported walls. A single faint wall may be inferred from its two neighbors."""
    candidates = measured_walls(band, front, rear, first, stop, step, widths)
    if len(candidates) < 4:
        return []
    value = np.zeros(len(candidates))
    previous = np.full(len(candidates), -1)
    linked = np.zeros(len(candidates), bool)
    for right, wall in enumerate(candidates):
        for left in range(right - 1, -1, -1):
            neighbor = candidates[left]
            distance = (wall.wall.column - neighbor.wall.column) * step
            if distance < widths[0]:
                continue
            if distance > widths[1]:
                earlier = int(value[:left + 1].argmax())
                if value[earlier] - .8 > value[right]:
                    value[right], previous[right], linked[right] = value[earlier] - .8, earlier, False
                break
            period = (wall.period + neighbor.period) * step / 2
            residual = abs(distance - period) / period
            if (residual > .23 or not compatible_periods(wall.period, neighbor.period)
                    or not (wall.visible or neighbor.visible)):
                continue
            support = (wall.weight + neighbor.weight) / 2 + (.14 if wall.visible and neighbor.visible else -.14)
            reward = value[left] + support - 2 * residual - (0 if linked[left] else .4)
            if reward > value[right]:
                value[right], previous[right], linked[right] = reward, left, True
    divisions = []
    right = int(value.argmax())
    while previous[right] >= 0:
        left = previous[right]
        if linked[right]:
            divisions.append((left, right))
        right = left
    left_ends = {left for left, _ in divisions}
    right_ends = {right for _, right in divisions}
    interior = left_ends & right_ends
    supported = [(candidates[left].wall, candidates[right].wall) for left, right in reversed(divisions)
                 if (candidates[left].visible or left in interior)
                 and (candidates[right].visible or right in interior)]
    return supported if len(supported) >= 3 else []
