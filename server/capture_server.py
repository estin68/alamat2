"""Run the local capture dashboard with an optional street-only frontage plan."""
from collections import Counter
from copy import copy
from itertools import groupby, pairwise
from types import SimpleNamespace
from uuid import UUID

from alephgeo import capture, dashboard, mesh, streetview
from alephgeo.geo import Line, RoadIndex, corners, ring_contains

from capture_cli import local_resume_readme
from capture_roads import CaptureClient
from frontage import frontage_road, search_bounds


def split_frontage_ways(ways, road):
    chosen, neighbors = [], []
    way_ids = set(road["way_ids"])
    cuts = road["edges"] | {(b, a): (end, start) for (a, b), (start, end) in road["edges"].items()}
    for way in ways:
        if way["id"] not in way_ids:
            neighbors.append(way)
            continue
        points = map(tuple, way["points"])
        edges = ((cuts.get((a, b)), (a, b), (a_node, b_node))
                 for (a, a_node), (b, b_node) in pairwise(zip(points, way["nodes"], strict=True)))
        # Retain unselected runs of a way in the neighborhood index if the way bends away or returns.
        for matched, run in groupby(edges, key=lambda edge: edge[0] is not None):
            coordinates, nodes = [], []
            for cut, original, (a_node, b_node) in run:
                start, end = cut if matched else original
                if not coordinates:
                    coordinates.append(start)
                    nodes.append(a_node)
                coordinates.append(end)
                nodes.append(b_node)
            (chosen if matched else neighbors).append(dict(way, points=coordinates, nodes=nodes))
    return chosen, neighbors


def plan_matched_street(client, road, ways, metadata, options, progress):
    """Attribute panoramas against the neighborhood before sampling the chosen frontage."""
    polygon = road["polygon"]
    chosen, neighbors = split_frontage_ways(ways, road)
    paths = streetview.roads(chosen, polygon, options["depth"])
    path_counts = Counter()
    for path in paths:
        identity = path["osm_id"]
        path_counts[identity] += 1
        path["id"] = f"way-{identity}-{path_counts[identity]}"
    lines = [Line(path["points"]) for path in paths]
    index = RoadIndex(lines, radius=8)

    context = streetview.roads(neighbors, corners(search_bounds(polygon)), "all")
    frontage_index = len(context)
    # The connected chain represents one frontage at its internal OSM way boundaries.
    if paths:
        context.append(dict(paths[0], points=road["points"]))
    context_lines = [Line(path["points"]) for path in context]
    context_index = RoadIndex(context_lines)
    ring = [*polygon, polygon[0]]
    panoramas = [view for view in streetview.coverage(client, polygon, progress, options["streetview_workers"])
                 if ring_contains(ring, (view["lat"], view["lon"]))]
    spacing = options["step"]
    groups = [[] for _ in paths]
    for count, view in enumerate(panoramas, 1):
        point = (view["lat"], view["lon"])
        match = streetview.match_road(context, context_lines, context_index, point, spacing)
        if match and match["path_index"] == frontage_index and match["road_distance"] <= 8:
            candidates = ((distance, i, along) for i, segments in index.near(point).items()
                          for along, distance in [lines[i].project(point, segments)])
            nearest = min(candidates, default=None)
            if nearest and nearest[0] <= 8:
                distance, i, along = nearest
                groups[i].append(dict(view, path_index=i, path_meters=along, road_distance=distance,
                                      heading=lines[i].heading(along, spacing), match_method=match["match_method"]))
        progress("Matching panoramas", count, len(panoramas))

    samples, gaps = [], []
    for path, line, group in zip(paths, lines, groups, strict=True):
        stops = list(streetview.select_stops(group, spacing))
        samples.extend(dict(view, stop_in_path=stop) for stop, view in enumerate(stops, 1))
        positions = [0, *(view["path_meters"] for view in stops), line.length]
        for i, (start, end) in enumerate(pairwise(positions)):
            limit = spacing / 2 if i in (0, len(positions) - 2) else spacing
            if not stops or end - start > limit * (1 + 1e-7):
                gaps.append(dict(path_id=path["id"], start=line.at(start), end=line.at(end), meters=end - start))
    return dict(mode="streetview", full_sphere=options["full_sphere"], paths=paths, samples=samples, results=[],
                coverage=dict(available=len(panoramas), excluded=len(panoramas) - sum(map(len, groups)),
                              gaps=gaps, spacing=spacing),
                length=sum(line.length for line in lines), osm_data_at=metadata["osm_data_at"],
                osm_source_url=metadata["source_url"], frontage=dict(status="matched", name=road["name"]))


def plan_frontage(client, polygon, options, progress, reference=None):
    progress("Finding frontage road")
    bounds = search_bounds(polygon)
    # A camera near the edge of the frontage corridor can belong to a road outside the search area.
    ways, metadata = client.maps.data(search_bounds(corners(bounds)), progress=progress)
    road, outcome = frontage_road(polygon, ways, options["depth"], bounds, reference)

    if road:
        stage = plan_matched_street(client, road, ways, metadata, options, progress)
    elif outcome != "area":
        stage = dict(mode="streetview", full_sphere=options["full_sphere"], paths=[], samples=[], results=[],
                     coverage=dict(available=0, excluded=0, gaps=[], spacing=options["step"]), length=0,
                     osm_data_at=metadata["osm_data_at"], osm_source_url=metadata["source_url"],
                     frontage=dict(status=outcome))
    else:
        street_client = copy(client)
        street_client.maps = SimpleNamespace(data=lambda area, **kwargs: (ways, metadata))
        stage = streetview.plan(street_client, polygon, options, progress, allow_empty=True)
        if not stage["paths"]:
            stage["frontage"] = dict(status="none")

    other_sources = [source for source in options["include"] if source != "streetview"]
    if other_sources and other_sources != ["mesh"]:
        run = capture.plan(client, polygon, {**options, "include": other_sources}, progress)
        run["options"] = options
        run["stages"].insert(0, stage)
        return run

    stages = [stage]
    if other_sources:
        # Planning mesh alone would make coverage mandatory even though Street View was also selected.
        model = mesh.plan(client, polygon, options["mesh_level"], options["mesh_workers"], progress, allow_empty=True)
        stages.append(dict(model, notes=capture.MESH_NOTES))
    return dict(format="aleph-python", version=capture.FORMAT_VERSION,
                polygon=[list(point) for point in polygon], options=options,
                started_at=capture.now(), state="planned", stages=stages)


def capture_request_id(job):
    run = getattr(job, "run", None) or {}
    return getattr(job, "request_id", None) or run.get("requestId")


class AlamatDashboard(dashboard.Dashboard):
    def handle(self, method, parts, query, body):
        if method == "GET" and len(parts) == 3 and parts[:2] == ["api", "capture-request"]:
            request_id = parts[2]
            if str(UUID(request_id)) != request_id:
                raise ValueError("Invalid capture request ID.")
            for folder in self.root.glob("aleph-*"):
                try:
                    _, run, _ = self.load(folder.name)
                except (OSError, ValueError, KeyError, TypeError):
                    continue
                if run.get("requestId") == request_id:
                    return dict(capture=folder.name)
            return None
        if method != "POST" or parts != ["api", "stop"]:
            return super().handle(method, parts, query, body)

        with self.lock:
            job = self.job
            if "job" in body and (
                not job or job.id != body["job"]
                or (job.folder.name if job.folder else None) != body.get("capture")
                or ("requestId" in body and capture_request_id(job) != body["requestId"])
            ):
                return self.job_state()
            return self.stop()

    def client(self, job, delay):
        return CaptureClient(delay, cancel=job.check, cache_dir=self.cache_dir, refresh=self.refresh)

    def job_state(self):
        with self.lock:
            state = super().job_state()
            request_id = capture_request_id(self.job)
            if state and request_id:
                state["requestId"] = request_id
            return state

    def plan(self, body):
        request_id = body.get("requestId")
        if request_id is not None and (not isinstance(request_id, str) or str(UUID(request_id)) != request_id):
            raise ValueError("Invalid capture request ID.")
        polygon, options = dashboard.area_and_options(body)

        def work(job):
            client = self.client(job, options["delay"])
            if body.get("frontage") is True and "streetview" in options["include"]:
                job.run = plan_frontage(client, polygon, options, job.progress, body.get("frontagePath"))
            else:
                job.run = capture.plan(client, polygon, options, job.progress)
            if request_id:
                job.run["requestId"] = request_id
            job.preview = dashboard.preview(job.run)

        with self.lock:
            self.start("plan", work)
            self.job.request_id = request_id
            return self.job_state()

    def capture(self, body):
        request_id = body.get("requestId")
        with self.lock:
            job = self.job
            if request_id is not None and capture_request_id(job) != request_id:
                raise ValueError("This capture plan is no longer active.")
            if request_id and job.kind == "capture":
                return self.job_state()
            with local_resume_readme():
                return super().capture(body)

    def detail(self, identity):
        result = super().detail(identity)
        if "streetview" in result["stages"]:
            _, stage, _ = self.stage(identity, "streetview")
            if frontage := stage.get("frontage"):
                result["stages"]["streetview"]["frontage"] = frontage
        return result


if __name__ == "__main__":
    raise SystemExit("旧调查入口已退役，请使用 npm run addresses:server 和逐户调查工作台。")
