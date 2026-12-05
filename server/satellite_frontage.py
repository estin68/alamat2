"""Propose terrace-house cells from a georeferenced, north-up satellite raster."""

import json
import math
import os
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cached_property
from itertools import pairwise
from pathlib import Path

import cv2
import numpy as np
import rasterio
from rasterio.enums import ColorInterp
from rasterio.windows import Window
from shapely import contains_xy, get_coordinates, get_parts, line_interpolate_point
from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import nearest_points, unary_union

from roof_divisions import CELL_WIDTH, DEPTHS, STEP, analyse_strip, corner_eave, measured_outer_wall

CAPTURES = Path(__file__).resolve().parents[1] / "captures"


def missing_tiles(gap, zoom=20):
    """Web Mercator tiles meeting the actual uncovered polygon, including partial tiles."""
    if gap.is_empty:
        return []
    n = 2 ** zoom
    west, south, east, north = gap.bounds
    col = lambda lon: math.floor((lon / 360 + .5) * n)
    row = lambda lat: math.floor((.5 - math.asinh(math.tan(math.radians(lat))) / (2 * math.pi)) * n)
    def latitude(y):
        return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))
    tiles = []
    for y in range(row(north), row(south) + 1):
        for x in range(col(west), col(east) + 1):
            area = box(x / n * 360 - 180, latitude(y + 1), (x + 1) / n * 360 - 180, latitude(y))
            if gap.intersection(area).area * 111_320 ** 2 >= 1:
                tiles.append(f"{zoom}/{x}/{y}")
    return tiles


class Raster:
    def __init__(self, manifest, grid, filename="satellite.png"):
        self.path = manifest.with_name(filename)
        self.revision = self.path.stat().st_mtime_ns
        zoom, self.left, self.top, self.width, self.height = (
            grid[key] for key in ("zoom", "left", "top", "width", "height"))
        if not all(type(n) is int for n in (zoom, self.left, self.top, self.width, self.height)) or not 1 <= zoom <= 21:
            raise ValueError("Invalid satellite pixel grid.")
        self.size = 256 * 2 ** zoom
        if not (0 <= self.left < self.left + self.width <= self.size
                and 0 <= self.top < self.top + self.height <= self.size):
            raise ValueError("Satellite mosaic falls outside its pixel grid.")
        self.resolution = 40_075_016.686 / self.size
        self.bounds = self.pixel_box(0, 0, self.width, self.height)

    def lonlat(self, column, row):
        return (column / self.size * 360 - 180,
                math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * row / self.size)))))

    def pixel_box(self, x, y, right, bottom):
        west, north = self.lonlat(self.left + x, self.top + y)
        east, south = self.lonlat(self.left + right, self.top + bottom)
        return box(west, south, east, north)

    def mask_parts(self, alpha, x, y):
        height, width = alpha.shape
        if alpha.min() >= 250:
            yield self.pixel_box(x, y, x + width, y + height)
            return
        if alpha.max() < 250:
            return
        active = {}
        for offset in range(height + 1):
            valid = alpha[offset] >= 250 if offset < height else np.zeros(width, bool)
            edges = np.flatnonzero(np.diff(np.r_[False, valid, False]))
            spans = set(zip(edges[::2], edges[1::2], strict=True))
            for left, right in active.keys() - spans:
                yield self.pixel_box(x + left, y + active.pop((left, right)), x + right, y + offset)
            for span in spans - active.keys():
                active[span] = offset

    def validate_image(self, image):
        if image.shape != (self.height, self.width) or any(t != "uint8" for t in image.dtypes):
            raise ValueError("Image dimensions or bands do not match the satellite grid.")

    @cached_property
    def png_pixels(self):
        # PNG is sequential. Decode it once per survey, then read each road's pixels
        # at random. A large capture uses an anonymous, read-only disk mapping.
        with rasterio.open(self.path, driver="PNG") as image:
            self.validate_image(image)
            if self.width * self.height <= 2_000_000:
                return read_window(image, Window(0, 0, self.width, self.height))
            stripe_rows = max(1, min(256, 1_048_576 // self.width))
            with tempfile.TemporaryFile() as spool:
                for y in range(0, self.height, stripe_rows):
                    window = Window(0, y, self.width, min(stripe_rows, self.height - y))
                    spool.write(np.ascontiguousarray(read_window(image, window)))
                spool.flush()
                return np.memmap(spool, dtype=np.uint8, mode="r", shape=(self.height, self.width, 4))

    @contextmanager
    def open(self):
        if self.path.suffix == ".png":
            yield self.png_pixels
        else:
            with rasterio.open(self.path, driver="GTiff") as image:
                self.validate_image(image)
                yield image

    @cached_property
    def footprint(self):
        """Read alpha in bounded windows, including holes inside a capture polygon."""
        parts = []
        opaque = True
        try:
            with self.open() as image:
                for y in range(0, self.height, 1024):
                    for x in range(0, self.width, 1024):
                        window = Window(x, y, min(1024, self.width - x), min(1024, self.height - y))
                        alpha = read_window(image, window, alpha_only=True)
                        opaque = opaque and alpha.min() >= 250
                        parts.extend(self.mask_parts(alpha, x, y))
        except (OSError, ValueError, rasterio.errors.RasterioError):
            return Polygon()
        return self.bounds if opaque else unary_union(parts)

    def sample(self, x, y, coordinate):
        origin, unit = coordinate(Point(0, 0)), coordinate(Point(1, 1))
        longitude = origin["lng"] + x * (unit["lng"] - origin["lng"])
        latitude = origin["lat"] + y * (unit["lat"] - origin["lat"])
        columns = (longitude / 360 + .5) * self.size - self.left - .5
        rows = (.5 - np.arcsinh(np.tan(np.deg2rad(latitude))) / (2 * np.pi)) * self.size - self.top - .5
        try:
            with self.open() as image:
                return sample_window(image, columns.astype(np.float32), rows.astype(np.float32))
        except (OSError, ValueError, rasterio.errors.RasterioError):
            return np.zeros((*columns.shape, 4), dtype=np.uint8)


def read_window(image, window, *, alpha_only=False):
    if isinstance(image, np.ndarray):
        pixels = image[window.toslices()]
        return pixels[:, :, 3] if alpha_only else pixels
    alpha = image.dataset_mask(window=window)
    colors = image.colorinterp
    if ColorInterp.palette in colors:
        table = np.zeros((256, 4), np.uint8)
        for i, color in image.colormap(1).items():
            table[i] = color
        pixels = table[image.read(1, window=window)]
        pixels[:, :, 3] = np.minimum(pixels[:, :, 3], alpha)
        return pixels[:, :, 3] if alpha_only else pixels
    if alpha_only:
        return alpha
    bands = (tuple(colors.index(band) + 1 for band in (ColorInterp.red, ColorInterp.green, ColorInterp.blue))
             if ColorInterp.red in colors else (1, 1, 1))
    return np.dstack((*image.read(bands, window=window), alpha))


def sample_window(image, columns, rows):
    # Include both source pixels needed by bilinear interpolation, even across tiles.
    left = max(0, math.floor(columns.min()))
    top = max(0, math.floor(rows.min()))
    height, width = image.shape[:2]
    right = min(width, math.floor(columns.max()) + 2)
    bottom = min(height, math.floor(rows.max()) + 2)
    if right <= left or bottom <= top:
        return np.zeros((*columns.shape, 4), np.uint8)
    if (right - left) * (bottom - top) > 4_000_000 or max(right - left, bottom - top, *columns.shape) >= 32_767:
        # Disjoint or long strips can span many source blocks. Bound both the read
        # and OpenCV's signed 16-bit image dimensions.
        axis = int(columns.shape[1] > columns.shape[0])
        pieces = zip(np.array_split(columns, 2, axis), np.array_split(rows, 2, axis), strict=True)
        return np.concatenate([sample_window(image, u, v) for u, v in pieces], axis=axis)
    window = Window(left, top, right - left, bottom - top)
    return cv2.remap(read_window(image, window), columns - left, rows - top, cv2.INTER_LINEAR)


def capture_versions():
    configured = os.environ.get("ALAMAT_FRONTAGE_CAPTURE")
    manifests = (Path(configured) / "manifest.json",) if configured else CAPTURES.glob("aleph-*/manifest.json")
    revisions = []
    for path in manifests:
        try:
            stamp = path.stat().st_mtime_ns
        except OSError:
            continue
        files = []
        # Aleph's tiled GeoTIFF and PNG contain the same clipped, full-resolution pixels.
        for filename in ("satellite.tif", "satellite.png"):
            try:
                files.append((filename, path.with_name(filename).stat().st_mtime_ns))
            except OSError:
                continue
        if files:
            revisions.append((path, stamp, tuple(files)))
    return tuple(sorted(revisions))


def available_rasters(versions):
    captures = []
    for manifest, _, files in versions:
        try:
            data = json.loads(manifest.read_text())
            if data["state"] != "complete":
                continue
            stage = next(item for item in data["stages"] if item["mode"] == "satellite")
            alternatives = []
            for filename, _ in files:
                try:
                    raster = Raster(manifest, stage["grid"], filename)
                except OSError:
                    continue
                if raster.resolution <= .30:
                    alternatives.append(raster)
            if alternatives:
                captures.append(alternatives)
        except (OSError, ValueError, TypeError, KeyError, StopIteration):
            continue
    return captures


class Mosaic:
    def __init__(self, rasters):
        self.rasters = rasters

    @cached_property
    def footprint(self):
        return unary_union([r.footprint for r in self.rasters])

    def sample(self, x, y, coordinate):
        result = np.zeros((*x.shape, 4), np.uint8)
        lo, hi = coordinate(Point(x.min(), y.min())), coordinate(Point(x.max(), y.max()))
        extent = box(lo["lng"], lo["lat"], hi["lng"], hi["lat"])
        for raster in self.rasters:
            if raster.bounds.intersects(extent):
                pixels = raster.sample(x, y, coordinate)
                take = (result[:, :, 3] < 250) & (pixels[:, :, 3] >= 250)
                result[take] = pixels[take]
                if (result[:, :, 3] >= 250).all():
                    break
        return result


def raster_for(area, versions=None):
    rasters = []
    for alternatives in available_rasters(capture_versions() if versions is None else versions):
        if not alternatives[0].bounds.intersects(area):
            continue
        for raster in alternatives:
            if raster.footprint.intersects(area):
                rasters.append(raster)
                break
    rasters.sort(key=lambda r: (r.resolution, -r.revision, str(r.path)))
    return Mosaic(rasters) if rasters else None


def rectify(line, side, start, end, raster, coordinate):
    stations = np.arange(start, end, STEP)
    center = get_coordinates(line_interpolate_point(line, stations))
    before = get_coordinates(line_interpolate_point(line, np.maximum(stations - 5, 0)))
    after = get_coordinates(line_interpolate_point(line, np.minimum(stations + 5, line.length)))
    tangent = after - before
    normal = tangent[:, [1, 0]] * np.array([-side, side]) / np.linalg.norm(tangent, axis=1)[:, None]
    grid = center[None, :, :] + DEPTHS[:, None, None] * normal[None, :, :]
    return raster.sample(grid[:, :, 0], grid[:, :, 1], coordinate), grid


def across_frontage(roof, road, branch, frontage):
    if roof.equals(road):
        return False
    if LineString([roof, road]).crosses(frontage):
        return True
    if road.distance(frontage) > 1e-6:
        return False
    # The closest point can be the intersection itself. Follow the branch a
    # short distance in each available direction to establish its side.
    station = branch.project(road)
    nearby = {max(0., station - 3.), min(branch.length, station + 3.)} - {station}
    return bool(nearby) and all(LineString([roof, branch.interpolate(s)]).crosses(frontage) for s in nearby)


def roadside_support(outline, named_roads, buildings, frontage=None):
    """Parking bays and road islands can repeat like roof divisions near a competing road."""
    if named_roads.is_empty or outline.distance(named_roads) >= 8:
        return True
    if outline.intersection(buildings).area >= .2 * outline.area:
        return True
    if frontage is None:
        return False
    for branch in get_parts(named_roads):
        if outline.distance(branch) < 8:
            roof, road = nearest_points(outline, branch)
            # A side road that ends on the opposite kerb cannot own this row.
            if not across_frontage(roof, road, branch, frontage):
                return False
    return True


@dataclass
class Frontage:
    row: str
    station: float
    outline: object
    support: float
    setback: float
    pending: bool
    anchors: tuple[float, ...] = ()
    checked_approach: bool = False


@dataclass(frozen=True)
class FrontageObservation:
    road: int
    side: int
    station: float
    depth: float
    entrance: bool


def reviewed_corner(strip, front, rear, choices, station, junction_ends):
    if len(choices) < 3:
        return None
    # An observed entrance may restore an end unit. Interior dividers are
    # still supplied by the normal row scan.
    direction = -1 if station < choices[0][1] else 1 if station > choices[-1][0] else 0
    if not direction or not junction_ends[int(direction > 0)]:
        return None
    edge = choices[0] if direction < 0 else choices[-1]
    replacing = edge[0] <= station <= edge[1]
    if direction < 0:
        inner = edge[1] if replacing else edge[0]
        neighbors = choices[1:4] if replacing else choices[:3]
    else:
        inner = edge[0] if replacing else edge[1]
        neighbors = choices[-4:-1] if replacing else choices[-3:]
    if len(neighbors) < 3 or any(a[1] != b[0] for a, b in pairwise(neighbors)):
        return None
    pitch = float(np.median([end - start for start, end, _ in neighbors]))
    outer = edge[0] if direction < 0 else edge[1]
    expected = outer if replacing else inner + direction * pitch
    width_range = (max(CELL_WIDTH[0] / STEP, .65 * pitch), min(CELL_WIDTH[1] / STEP, 1.45 * pitch))
    lo, hi = sorted(inner + direction * width for width in width_range)
    if replacing:
        lo, hi = max(lo, expected - 1.5 / STEP), min(hi, expected + 1.5 / STEP)
    wall = measured_outer_wall(strip, front, rear, inner, expected, (math.ceil(lo), math.floor(hi)))
    if wall is None:
        return None
    column, slope = wall
    left, right = sorted((inner, column))
    if not left - 1 / STEP <= station <= right + 1 / STEP:
        return None
    return left, right, column, slope, min(support for _, _, support in neighbors), edge[:2] if replacing else None


def outline_between(left, right, grid, front, rear, lean_front, lean_rear):
    """A divider's three vertices are shared verbatim by the cells on either side."""
    width = len(front)

    def divider(x):
        half = (rear[x] - front[x]) / 2
        near = int(np.clip(round(x - half * lean_front[x]), 0, width - 1))
        far = int(np.clip(round(x + half * lean_rear[x]), 0, width - 1))
        return near, grid[round((front[x] + rear[x]) / 2), x], far

    a, mid_a, c = divider(left)
    b, mid_b, d = divider(right)
    if b <= a or d <= c:
        return Polygon()
    # Sampling eaves on a common lattice keeps adjacent polygons in agreement.
    def eave(lo, hi, profile):
        cols = np.unique(np.r_[lo, np.arange((lo + 3) // 4 * 4, hi, 4), hi]).astype(int)
        return grid[profile[cols], cols]
    return Polygon([*eave(a, b, front), mid_b, *reversed(eave(c, d, rear)), mid_a])


def street_cells(paths, raster, coordinate, boundary, intersections, other_roads, named_roads, buildings, *, observations=()):
    blocked = other_roads.buffer(2.5)
    features = []
    for index, line in enumerate(paths.geoms):
        for side, junctions in intersections(line).items():
            stations = sorted({0, line.length, *junctions})
            for section, (start, end) in enumerate(pairwise(stations)):
                if end - start < CELL_WIDTH[0]:
                    continue
                strip, grid = rectify(line, side, start, end, raster, coordinate)
                if not (strip[:, :, 3] >= 250).any():
                    continue
                x, y = grid[:, :, 0], grid[:, :, 1]
                intersection = contains_xy(blocked, x, y)
                back_lane = np.where(intersection.any(axis=0), intersection.argmax(axis=0), len(DEPTHS))
                building = contains_xy(buildings, x, y)
                junction_ends = (start in junctions, end in junctions)
                rows, front, rear, near, far = analyse_strip(strip, back_lane, building, junction_ends=junction_ends,
                                                             road_pixels=intersection)
                checks_by_row = [[] for _ in rows]
                for entry in observations:
                    if entry.road != index or entry.side != side or not start <= entry.station < end:
                        continue
                    column = min(len(front) - 1, round((entry.station - start) / STEP))
                    if not DEPTHS[front[column]] - 1 <= entry.depth <= DEPTHS[rear[column]] + 1:
                        continue
                    matches = sorted((max(0, first - column, column - last), i)
                                     for i, (first, last, _, _) in enumerate(rows)
                                     if first - 2 / STEP <= column <= last + 2 / STEP)
                    if matches and (len(matches) == 1 or matches[0][0] < matches[1][0]):
                        checks_by_row[matches[0][1]].append((column, entry.entrance))

                def station(left, right):
                    return start + STEP * (left + right) / 2

                for (first, last, choices, openings), reviews in zip(rows, checks_by_row, strict=True):
                    row = f"{index}-{side}-{section}-{first}"
                    if reviews and not any(entrance for _, entrance in reviews):
                        continue
                    used = []
                    def append(left, right, support, pending, anchors=(), *, wall=None):
                        fit_front, fit_near, fit_far = front, near, far
                        if wall:
                            column, slope = wall
                            inner = right if column == left else left
                            fit_front = corner_eave(strip, front, inner, column)
                            fit_near, fit_far = near.copy(), far.copy()
                            fit_near[column] = fit_far[column] = slope
                        outline = outline_between(left, right, grid, fit_front, rear, fit_near, fit_far)
                        if not outline.is_valid or outline.area < 12:
                            return False
                        parts = [part for part in get_parts(outline.intersection(boundary).difference(blocked))
                                 if part.geom_type == "Polygon" and part.area >= 12]
                        if not pending and (len(parts) != 1 or parts[0].area < .93 * outline.area
                                            or not 30 <= parts[0].area <= 285
                                            or (wall is None and not roadside_support(parts[0], named_roads, buildings, line))):
                            return False
                        for part in parts:
                            features.append(Frontage(row, station(left, right), part, support,
                                                     float(np.mean(DEPTHS[front[left:right + 1]])), pending, anchors,
                                                     checked_approach=wall is not None))
                        return bool(parts)
                    replaced = set()
                    for column, entrance in reviews:
                        corner = reviewed_corner(strip, front, rear, choices, column, junction_ends) if entrance else None
                        if corner is None:
                            continue
                        left, right, wall, slope, support, previous = corner
                        if previous not in replaced and not any(left < b and a < right for a, b in used):
                            if append(left, right, support, False, wall=(wall, slope)):
                                used.append((left, right))
                                if previous is not None:
                                    replaced.add(previous)
                    for left, right, support in choices:
                        if (left, right) not in replaced and append(left, right, support, False):
                            used.append((left, right))
                    measured = set(used)
                    for opening in openings:
                        if (all(edge in measured for edge in opening.neighbors)
                                and not any(opening.left < b and a < opening.right for a, b in used)):
                            anchors = tuple(station(*edge) for edge in opening.neighbors)
                            if append(opening.left, opening.right, opening.support, False, anchors):
                                used.append((opening.left, opening.right))
                    used.sort()
                    for left, right in zip([first, *(b for _, b in used)], [*(a for a, _ in used), last]):
                        if (right - left) * STEP >= CELL_WIDTH[0]:
                            append(left, right, 0., True)
    return features
