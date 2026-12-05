"""Freeze Google camera positions, street-facing coverage and independent survey outlines."""

import argparse
import json
import math
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from time import sleep

from shapely.geometry import LineString, Point, mapping

from house_survey_geometry import SurveyGeometry
from house_survey_google import GoogleSurvey, SurveyError, survey_tiles
from house_survey_store import atomic_bytes
from street_view_geometry import azimuth, make_pose


def load(path):
    return json.loads(path.read_text())


def persist(path, value):
    atomic_bytes(path, json.dumps(value, ensure_ascii=False, sort_keys=True).encode())
    return value


def memo(path, work):
    if path.is_file():
        return load(path)
    return persist(path, work())


def retry(work):
    for attempt in range(3):
        try:
            return work()
        except SurveyError as error:
            if attempt == 2 or error.code not in {"google_quota", "google_unavailable", "vision_unavailable"}:
                raise
            sleep(2 ** (attempt + 1))


def parallel(items, work, workers=6):
    failures = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = {pool.submit(work, item): item for item in items}
        for fut in as_completed(pending):
            try:
                fut.result()
            except Exception as error:
                failures.append((str(pending[fut])[:90], type(error).__name__, getattr(error, "code", "")))
    if failures:
        raise RuntimeError(f"{len(failures)} unfinished tasks, first three: {failures[:3]}")


class Road:
    def __init__(self, number, coordinates):
        self.number = number
        self.geo = SurveyGeometry(LineString(coordinates))
        self.line = self.geo.local(LineString(coordinates))
        self.area = self.geo.geographic(self.line.buffer(23, cap_style="flat"))

    def bearing(self, station):
        return azimuth(
            self.line.interpolate(max(0, station - 3)),
            self.line.interpolate(min(self.line.length, station + 3)),
        )

    def position(self, station, offset=0):
        point = self.line.interpolate(max(0, min(self.line.length, station)))
        angle = math.radians(self.bearing(station) + 90)
        return self.geo.unproject(
            Point(point.x + offset * math.sin(angle), point.y + offset * math.cos(angle))
        )

    def project(self, point):
        local = self.geo.local_point(point)
        distance = self.line.project(local)
        center = self.line.interpolate(distance)
        yaw = math.radians(self.bearing(distance))
        offset = (local.x - center.x) * math.cos(yaw) - (local.y - center.y) * math.sin(yaw)
        return distance, offset


def roads_at(root):
    return {k: Road(k, v) for k, v in load(root / "streets.json")["streets"].items()}


def freeze_cameras(root, roads):
    provider = GoogleSurvey(lambda _: None)
    for key, road in roads.items():
        path = root / "cameras" / key
        samples = range(math.ceil(road.line.length / 4) + 1)

        def locate(index):
            where = road.position(min(road.line.length, index * 4))
            memo(path / f"metadata-{index:03d}.json", lambda: retry(lambda: provider.metadata(where)))

        parallel(samples, locate)
        stops = {}
        for index in samples:
            stop = load(path / f"metadata-{index:03d}.json")
            if stop:
                station, offset = road.project(stop["point"])
                if abs(offset) <= 7 and 0.4 < station < road.line.length - 0.4:
                    stops[stop["pano"]] = {**stop, "station": round(station, 2), "offset": round(offset, 2)}
        ordered = sorted(stops.values(), key=lambda v: v["station"])
        persist(path / "stops.json", ordered)
        frames = []
        for index, stop in enumerate(ordered):
            for side, turn in (("L", -90), ("R", 90)):
                tag = f"{index + 1:03d}-{side}"
                pose = make_pose(stop, road.bearing(stop["station"]) + turn, 0, 106)
                frames.append({"id": tag, "side": side, "pose": pose, "file": f"cameras/{key}/{tag}.jpg"})

        def capture(frame):
            file = root / frame["file"]
            if not file.is_file():
                reply = retry(lambda: provider.frame(frame["pose"], kind="census_context"))
                if not reply:
                    raise ValueError("Frozen panorama has no image")
                atomic_bytes(file, reply[1])

        parallel(frames, capture)
        persist(path / "frames.json", frames)
        print(f"J{key}: {len(ordered)} panorama stations, {len(frames)} survey views", flush=True)


def freeze_outlines(root, roads):
    provider = GoogleSurvey(lambda _: None)
    tiles = {(t.x, t.y): t for road in roads.values() for t in survey_tiles(road.area)}
    directory = root / "outlines"

    def path(tile):
        return directory / f"tile-{int(tile.x)}-{int(tile.y)}.json"

    def partition(tile):
        memo(path(tile), lambda: retry(lambda: provider.outlines(tile)))

    parallel(tiles.values(), partition, 4)
    for key, road in roads.items():
        proposals = [home for tile in survey_tiles(road.area) for home in load(path(tile))]
        geometry = SurveyGeometry(road.area)
        homes, gaps, obstacles = geometry.plan(proposals, road.position(0))
        selected = []
        for home in homes:
            target_road = geometry.local(LineString(home["road"]))
            front = geometry.local(LineString(home["frontage"])).interpolate(0.5, normalized=True)
            reference = geometry.unproject(target_road.interpolate(target_road.project(front)))
            station, cross = road.project(reference)
            if abs(cross) > 6 or not 0.5 < station < road.line.length - 0.5:
                continue
            home.update(street=f"Jalan Desa Temiang {key}")
            selected.append(home)
        persist(
            directory / f"J{key}.json",
            {"homes": selected, "gaps": gaps, "obstacles": obstacles, "selection": mapping(road.area)},
        )
        print(
            f"J{key}: {len(selected)} automatic household outlines, {len(gaps)} unresolved polygons",
            flush=True,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["cameras", "outlines"])
    parser.add_argument("work", type=Path)
    args = parser.parse_args()
    from dotenv import load_dotenv

    load_dotenv(Path.cwd() / ".env.local")
    roads = roads_at(args.work)
    (freeze_cameras if args.stage == "cameras" else freeze_outlines)(args.work, roads)
