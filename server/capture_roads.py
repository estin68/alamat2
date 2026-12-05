"""Read OSM roads by segment intersection, including ways with no local node."""
from array import array
from contextlib import ExitStack
from functools import cached_property
from itertools import pairwise
from math import hypot
from tempfile import TemporaryFile

import numpy as np
from alephgeo import pbf
from alephgeo.common import Client
from alephgeo.geo import clip, crosses, extent, ring_contains
from alephgeo.osm import Source


def read_node_block(task):
    path, entry = task
    values, groups = pbf.block(path, entry)
    granularity = values.get(17, 100)
    lat_offset = pbf.signed64(values.get(19, 0))
    lon_offset = pbf.signed64(values.get(20, 0))
    rows = []
    kinds = 0
    for group in groups:
        for kind, message in pbf.fields(group):
            kinds |= 1 << kind
            if kind == 1:
                row = pbf.columns(message)
                identity, lat, lon = (np.array([pbf.zigzag(row[key])]) for key in (1, 8, 9))
            elif kind == 2:
                row = pbf.columns(message)
                identity, lat, lon = (pbf.column(row.get(key, b"")) for key in (1, 8, 9))
                if not identity.size == lat.size == lon.size:
                    raise ValueError("Mismatched dense PBF coordinate columns.")
            else:
                continue
            rows.append((identity, (lat * granularity + lat_offset) / 1e9,
                         (lon * granularity + lon_offset) / 1e9))
    return kinds, rows


def way_bounds(path, entry, coordinates):
    values, groups = pbf.block(path, entry)
    if b"highway" not in pbf.StringTable(values[1]).values:
        return
    messages = [message for group in groups for kind, message in pbf.fields(group) if kind == 3]
    fields = [pbf.way_references(message) for message in messages]
    data = b"".join(fields)
    if not data:
        return

    # Packed node deltas restart at each way. Find each way's reference range within the block.
    owners = np.searchsorted(np.cumsum([len(field) for field in fields]),
                             np.flatnonzero(np.frombuffer(data, np.uint8) < 128), side="right")
    totals = np.cumsum(pbf.varints(data, True))
    way_indices, starts = np.unique(owners, return_index=True)
    lengths = np.diff(np.append(starts, len(totals)))
    references = totals - np.repeat(np.where(starts > 0, totals[starts - 1], 0), lengths)
    node_ids, latitudes, longitudes = coordinates
    indices = np.minimum(np.searchsorted(node_ids, references), node_ids.size - 1)
    known = node_ids[indices] == references
    lat, lon = latitudes[indices], longitudes[indices]
    bounds = (np.minimum.reduceat(np.where(known, lat, np.inf), starts),
              np.minimum.reduceat(np.where(known, lon, np.inf), starts),
              np.maximum.reduceat(np.where(known, lat, -np.inf), starts),
              np.maximum.reduceat(np.where(known, lon, -np.inf), starts))
    return way_indices, bounds


def read_roads(path, entry, wanted):
    values, groups = pbf.block(path, entry)
    strings = pbf.StringTable(values[1])
    all_ways = (message for group in groups for kind, message in pbf.fields(group) if kind == 3)
    for index, message in enumerate(all_ways):
        if index not in wanted:
            continue
        way = pbf.way_item(pbf.columns(message), strings, values.get(18, 1000))
        if way["tags"].get("highway"):
            yield way


def on_edge(point, start, end):
    tolerance = 1e-12
    if not all(min(a, b) - tolerance <= coordinate <= max(a, b) + tolerance
               for coordinate, a, b in zip(point, start, end, strict=True)):
        return False
    dy, dx = end[0] - start[0], end[1] - start[1]
    cross = dx * (point[0] - start[0]) - dy * (point[1] - start[1])
    return abs(cross) <= tolerance * hypot(dx, dy)


def road_meets_polygon(points, ring):
    if any(ring_contains(ring, point) for point in points):
        return True
    return any(crosses(a, b, c, d) or on_edge(c, a, b) or on_edge(a, c, d) or on_edge(b, c, d)
               for a, b in pairwise(points) for c, d in pairwise(ring))


def index_roads(reader):
    # Stream the regional coordinates to scratch files during indexing. Keep only bounds and block
    # locations after that so another small selection can load just the nodes it needs.
    with ExitStack() as scratch:
        buffers = [scratch.enter_context(TemporaryFile()) for _ in range(3)]
        blocks, count, last_node = [], 0, None
        tasks = ((reader.path, entry) for entry in reader.entries)
        for entry, (kinds, rows) in zip(reader.entries, reader.parallel(read_node_block, tasks), strict=True):
            first, last = None, None
            for identities, latitudes, longitudes in rows:
                if not identities.size:
                    continue
                if (np.diff(identities) <= 0).any() or (last_node is not None and identities[0] <= last_node):
                    raise ValueError("PBF nodes must be sorted by unique ID.")
                first = int(identities[0]) if first is None else first
                last = last_node = int(identities[-1])
                count += identities.size
                for column, buffer in zip((identities, latitudes, longitudes), buffers, strict=True):
                    buffer.write(column.tobytes())
            entry[2:] = kinds, first, last
            if kinds & 8:
                blocks.append(entry)
        if not count:
            return []

        for buffer in buffers:
            buffer.flush()
        positions = tuple(np.memmap(buffer, dtype=dtype, mode="r", shape=(count,))
                          for buffer, dtype in zip(buffers, (np.int64, np.float64, np.float64), strict=True))
        indexed = []
        for entry in blocks:
            reader.cancel()
            if geometry := way_bounds(reader.path, entry, positions):
                indexed.append((entry, *geometry))
        return indexed


class RoadExport(pbf.PBF):
    def __init__(self, path, cancel, roads):
        super().__init__(path, cancel)
        self.roads = roads

    def parallel(self, function, tasks, initializer=None, initargs=()):
        if function is not pbf.scan_ways:
            yield from super().parallel(function, tasks, initializer, initargs)
            return

        scan = list(tasks)
        results = super().parallel(function, scan, initializer, initargs)
        for (_, entry, xml, wanted), (bounds, selected) in zip(scan, results, strict=True):
            # Extend the primary way scan before the standard selector visits relations.
            if xml and wanted is None and (roads := self.roads.get(entry[0])):
                identities, nodes, chunk = selected
                seen = set(identities)
                extra = [road for road in roads if road["id"] not in seen]
                if extra:
                    rows = list(zip(identities, chunk.splitlines(keepends=True), strict=True))
                    rows.extend((road["id"], pbf.xml_object(road).encode("utf-8")) for road in extra)
                    rows.sort(key=lambda row: row[0])
                    nodes.extend(node for road in extra for node in road["nodes"])
                    selected = array("q", (identity for identity, _ in rows)), nodes, b"".join(row for _, row in rows)
            yield bounds, selected


class CaptureRoadSource(Source):
    """Reuse the regional road bounds across the dashboard's plans and exports."""
    snapshot = None

    def data(self, area, *, poi=False, progress=lambda *args: None):
        if poi:
            return super().data(area, poi=True, progress=progress)
        path, metadata = self.region(area, progress)
        batches = self.roads_near_area(path, area, progress)
        return [road for roads in batches.values() for road in roads
                if any(clip(a, b, area) for a, b in pairwise(road["points"]))], metadata

    def export(self, polygon, output, progress):
        area = extent(polygon)
        path, metadata = self.region(area, progress)
        ring = [*polygon, polygon[0]]
        crossing = {}
        for block, roads in self.roads_near_area(path, area, progress).items():
            self.client.check_cancel()
            crossing[block] = [road for road in roads if road_meets_polygon(road["points"], ring)]
        progress("Extracting OSM map")
        RoadExport(path, self.client.check_cancel, crossing).export(polygon, output)
        return metadata

    def roads_near_area(self, path, area, progress):
        stat = path.stat()
        signature = (path, stat.st_ino, stat.st_mtime_ns, stat.st_size)
        reader = pbf.PBF(path, self.client.check_cancel)
        snapshot = self.snapshot
        if snapshot is None or snapshot[0] != signature:
            progress("Indexing OSM roads")
            indexed_ways = index_roads(reader)
            snapshot = CaptureRoadSource.snapshot = signature, reader.entries, indexed_ways

        _, reader.entries, indexed_ways = snapshot
        south, west, north, east = area
        batches = {}
        progress("Reading roads")
        for entry, indices, (lows, lefts, highs, rights) in indexed_ways:
            self.client.check_cancel()
            candidates = indices[(lows <= north) & (highs >= south) & (lefts <= east) & (rights >= west)]
            if candidates.size:
                batches[entry[0]] = list(read_roads(path, entry, set(candidates.tolist())))

        wanted = {node for roads in batches.values() for road in roads for node in road["nodes"]}
        coordinates = {node: (lat, lon) for node, lat, lon in reader.nodes(wanted)}
        located = {}
        for block, roads in batches.items():
            self.client.check_cancel()
            for road in roads:
                if any(node not in coordinates for node in road["nodes"]):
                    raise ValueError("PBF extract contains incomplete way geometry.")
                points = [coordinates[node] for node in road["nodes"]]
                located.setdefault(block, []).append(dict(road, points=points))
        return located


class CaptureClient(Client):
    @cached_property
    def maps(self):
        return CaptureRoadSource(self)
