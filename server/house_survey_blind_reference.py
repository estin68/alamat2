"""Street View reference pass. Its output is private to the scorer, never to either camera arm."""

import argparse
import math
from collections import defaultdict
from itertools import combinations
from pathlib import Path
from statistics import median

from PIL import ImageDraw
from shapely.geometry import Point

from house_number_vision import object_schema
from house_survey_blind_capture import load, memo, parallel, persist, retry, roads_at
from house_survey_camera import project_box, reframe
from house_survey_geometry import image_box
from house_survey_google import BOX, GoogleSurvey, compare_literal, nullable, open_frame, plate_literal
from house_survey_store import atomic_bytes
from street_view_geometry import SIZE, image_ray, make_pose


CENSUS = object_schema(
    {
        "visibility": {
            "type": "string",
            "enum": ["frontages_visible", "obstructed", "no_residential_frontage"],
        },
        "gates": {
            "type": "array",
            "items": object_schema(
                {
                    "gate": BOX,
                    "threshold": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
                    "appearance": {"type": "string"},
                    "sign": nullable(BOX),
                    "literal": {"type": ["string", "null"]},
                }
            ),
        },
    }
)


def inspect_context(root, key, frame, provider):
    raw = (root / frame["file"]).read_bytes()
    prompt = (
        "Census of separate residential driveways or pedestrian entrances opening onto this camera's street. "
        "Count each private gate/ungated private entrance once. Two leaves and an adjacent walk-in door inside "
        "the same driveway/yard are one entrance. A corner wall, side wall, garage behind the property's main gate, "
        "empty lot, distant house facing another road, intersection, or an unseen dwelling is not an entrance. "
        "Inspect the entire frame; include an edge gate only when its center is visible and identifiable. "
        "For every distinct entrance give its outer gate box and threshold point at center of the driveway "
        "where the gate meets the ground (even if partly occluded). 0..1000 image coordinates, x right y down. "
        "Describe the distinctive colours, materials, pillars and wall in appearance without any numbers. "
        "If a fixed house-number plaque is on its gate, attached wall or house door, mark a tight sign box and "
        "copy the complete literal if legible, preserving attached prefixes, hyphens and suffixes. Separate "
        "street names/codes printed separately. Ignore bin numbers, cars, ads and speculative numbers. "
        "Use null when unclear. Report no gates when none can be individually identified."
    )
    with open_frame(raw, native=True) as image:
        return provider.vision("blind_gate_census", CENSUS, prompt, image, 3200)


def locate(road, frame, item):
    box = image_box(item["gate"])
    if not box:
        return None
    x, y = item["threshold"]
    if not (0 < x < 1000 and 0 <= y <= 1000):
        return None
    pose = frame["pose"]
    heading, elevation = image_ray(pose, x * SIZE / 1000, y * SIZE / 1000)
    # A threshold is on the ground plane. At a heavily occluded threshold the
    # geometric estimate is less certain; later observations can refine it.
    distance = 2.55 / math.tan(math.radians(max(5, -elevation)))
    distance = min(21, max(3, distance))
    yaw = math.radians(heading)
    cam = road.geo.local_point(pose["point"])
    point = road.geo.unproject(Point(cam.x + distance * math.sin(yaw), cam.y + distance * math.cos(yaw)))
    station, offset = road.project(point)
    if (frame["side"] == "L" and offset >= -1) or (frame["side"] == "R" and offset <= 1):
        return None
    return {
        "station": station,
        "offset": offset,
        "point": point,
        "frame": frame["id"],
        "side": frame["side"],
        "angle": abs(x - 500),
        "box": box,
        "appearance": item["appearance"],
        "sign": image_box(item.get("sign")),
        "scene": plate_literal(item.get("literal")),
    }


PAIR = object_schema(
    {
        "matches": {
            "type": "array",
            "items": object_schema({"first": {"type": "integer"}, "second": {"type": "integer"}}),
        }
    }
)


def indexed_view(root, frame, items):
    with open_frame((root / frame["file"]).read_bytes(), native=True) as original:
        photo = original.convert("RGB")
    pen = ImageDraw.Draw(photo)
    for i, item in enumerate(items, 1):
        l, t, r, b = [round(k * photo.width / 1000) for k in item["box"]]
        pen.rectangle((l, t, r, b), outline="#00ffee", width=2)
        pen.rectangle((l, max(0, t - 18), l + 24, t), fill="#001810")
        pen.text((l + 3, t - 17), str(i), fill="white", font_size=15)
    return photo


def linked_gates(root, road, frames, observations, provider):
    indexed = defaultdict(list)
    for item in observations:
        indexed[item["frame"]].append(item)
    active = [f for f in frames if indexed[f["id"]]]
    pairs = [
        (a, b)
        for a, b in combinations(active, 2)
        if a["side"] == b["side"]
        and 1.5 < abs(a["pose"]["station"] - b["pose"]["station"]) <= 23
        and any(abs(x["station"] - y["station"]) < 8 for x in indexed[a["id"]] for y in indexed[b["id"]])
    ]

    def compare(pair):
        a, b = pair

        def read():
            prompt = (
                "The two original Street View photographs face the same side of a street from different positions. "
                "Every cyan box and white index denotes a proposed private entrance in THAT photo. "
                "Identify which boxes depict exactly the same physical gate/driveway using its columns, metalwork, "
                "wall, roof and neighboring context. Each box can match at most one in the other photograph. "
                "Indices in one picture are independent from indices in the other. Return only confident pairs. "
                "Leave an entrance unmatched when it leaves the frame or a similar gate cannot be distinguished. "
                "Ignore text on plaques. The photos can have zero matches."
            )
            with (
                indexed_view(root, a, indexed[a["id"]]) as first,
                indexed_view(root, b, indexed[b["id"]]) as second,
            ):
                return retry(
                    lambda: provider.vision("blind_gate_pair", PAIR, prompt, first, 1000, extra=second)
                )

        return memo(root / "reference" / road.number / "pairs" / (a["id"] + "_" + b["id"] + ".json"), read)

    parallel(pairs, compare, 7)
    entries = {(frame, i): item for frame, items in indexed.items() for i, item in enumerate(items, 1)}
    parent = {k: k for k in entries}
    framesets = {k: {k[0]} for k in entries}

    def leader(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    edges = []
    for a, b in pairs:
        hits = compare((a, b))["matches"]
        for hit in hits:
            x, y = (a["id"], hit["first"]), (b["id"], hit["second"])
            if x in entries and y in entries:
                delta = abs(entries[x]["station"] - entries[y]["station"])
                if delta <= 8:
                    edges.append((delta, x, y))
    for _, x, y in sorted(edges):
        u, v = leader(x), leader(y)
        if u != v and not framesets[u] & framesets[v]:
            parent[v] = u
            framesets[u].update(framesets[v])
    groups = defaultdict(list)
    for k, item in entries.items():
        groups[leader(k)].append(item)
    return list(groups.values())


def registered_position(road, group, frames):
    rays = []
    for item in group:
        pose = frames[item["frame"]]["pose"]
        # The midpoint of the gate itself is on a stable vertical line across cameras.
        x = (item["box"][0] + item["box"][2]) / 2
        yaw = math.radians(image_ray(pose, x * SIZE / 1000, SIZE / 2)[0])
        camera = road.geo.local_point(pose["point"])
        rays.append((camera, math.sin(yaw), math.cos(yaw)))
    intersections = []
    for (a, ax, ay), (b, bx, by) in combinations(rays, 2):
        det = ax * by - ay * bx
        if abs(det) < 0.13:
            continue
        t = ((b.x - a.x) * by - (b.y - a.y) * bx) / det
        u = ((b.x - a.x) * ay - (b.y - a.y) * ax) / det
        if 2 < t < 33 and 2 < u < 33:
            station, offset = road.project(road.geo.unproject(Point(a.x + t * ax, a.y + t * ay)))
            if abs(station - median(i["station"] for i in group)) < 8 and 2 < abs(offset) < 25:
                intersections.append((station, offset))
    points = intersections or [(i["station"], i["offset"]) for i in group]
    return median(p[0] for p in points), median(p[1] for p in points), bool(intersections)


def census(root, key):
    road = roads_at(root)[key]
    frames = load(root / "cameras" / key / "frames.json")
    directory = root / "reference" / key
    provider = GoogleSurvey(lambda _: None)

    def scan(frame):
        memo(
            directory / "contexts" / (frame["id"] + ".json"),
            lambda: retry(lambda: inspect_context(root, key, frame, provider)),
        )

    parallel(frames, scan, 7)
    observations = defaultdict(list)
    for frame in frames:
        data = load(directory / "contexts" / (frame["id"] + ".json"))
        for gate in data["gates"]:
            item = locate(road, frame, gate)
            if item and 0.2 < item["station"] < road.line.length - 0.2:
                observations[frame["side"]].append(item)
    homes = []
    by_frame = {f["id"]: f for f in frames}
    for side in ("L", "R"):
        groups = linked_gates(
            root, road, [f for f in frames if f["side"] == side], observations[side], provider
        )
        located = [(*registered_position(road, items, by_frame), items) for items in groups]
        for index, (station, offset, triangulated, items) in enumerate(
            sorted(located, key=lambda x: x[0]), 1
        ):
            homes.append(
                {
                    "id": f"J{key}-{side}{index:03d}",
                    "street": key,
                    "side": side,
                    "station": round(station, 2),
                    "point": road.position(station, offset),
                    "triangulated": triangulated,
                    "observations": sorted(items, key=lambda x: x["angle"]),
                }
            )
    persist(directory / "gates.json", homes)
    print(f"J{key}: {len(homes)} reference gate groups from {len(frames)} images", flush=True)


def reference_read(root, street, home, frames, provider):
    folder = root / "reference" / street / "proof" / home["id"]
    reasons = []
    # Include a second look when available. Choice is based on physical
    # visibility alone, before either experiment arm has taken a photograph.
    choices = sorted(home["observations"], key=lambda v: (not bool(v["sign"]), v["angle"]))[:2]
    for n, obs in enumerate(choices, 1):
        frame = frames[obs["frame"]]
        raw = (root / frame["file"]).read_bytes()
        box, literal = obs["sign"], obs["scene"]
        source_pose = frame["pose"]
        if not box:
            region = obs["box"]
            heading, pitch = image_ray(
                source_pose, (region[0] + region[2]) * SIZE / 2000, (region[1] + region[3]) * SIZE / 2000
            )
            source_pose = make_pose(source_pose, heading, pitch + 4, 62)
            wide = folder / f"frontage-{n}.jpg"
            if not wide.exists():
                response = retry(lambda: provider.frame(source_pose, kind="reference_frontage"))
                if not response:
                    reasons.append("no_frontage_imagery")
                    continue
                atomic_bytes(wide, response[1])
            gate = project_box(frame["pose"], obs["box"], source_pose, visible_part=True)
            if gate is None:
                reasons.append("gate_out_of_view")
                continue
            finding = memo(
                folder / f"find-{n}.json",
                lambda: retry(
                    lambda: provider.find_frontage_sign(wide.read_bytes(), gate, obs["appearance"])
                ),
            )
            if finding.get("mount") not in {"gatepost", "wall", "door", "gate", "fixed_mailbox"}:
                reasons.append("no_attributable_fixed_plaque")
                continue
            box, literal = image_box(finding.get("box")), plate_literal(finding.get("literal"))
        if not box:
            reasons.append("no_visible_plaque")
            continue
        # The narrowed perspective is new Street View imagery, not interpolation.
        reframed = reframe(source_pose, box, 18)
        if not reframed:
            reasons.append("outside_view")
            continue
        pose, projected = reframed
        file = folder / f"detail-{n}.jpg"
        if not file.exists():
            shot = retry(lambda: provider.frame(pose, kind="reference_detail"))
            if not shot:
                reasons.append("no_detail_imagery")
                continue
            atomic_bytes(file, shot[1])
        detail = file.read_bytes()
        fixed = memo(
            folder / f"mounted-{n}.json",
            lambda: retry(lambda: provider.read_mounted_marker(detail, projected)),
        )
        observed = plate_literal(fixed.get("literal"))
        verified_box = image_box(fixed.get("box"))
        if (
            not observed
            or not verified_box
            or fixed.get("mount") not in {"gatepost", "wall", "door", "gate", "fixed_mailbox"}
        ):
            reasons.append("unreadable_fixed_plaque")
            continue
        if literal and compare_literal(literal) != compare_literal(observed):
            reasons.append("conflicting_scene_and_detail")
            continue
        ctx = f"The designated private gate in the second image is at {obs['box']} on a 0..1000 scale."
        ownership = memo(
            folder / f"owner-{n}.json",
            lambda: retry(
                lambda: provider.verify_plate_house(
                    detail, verified_box, "This narrow photograph is of a possible fixed plaque.", raw, ctx
                )
            ),
        )
        if not ownership.get("sameHouse"):
            reasons.append("ownership_unclear")
            continue

        def reread():
            second, crop = retry(lambda: provider.blind_read(detail, verified_box))
            atomic_bytes(folder / f"crop-{n}.png", crop)
            return second

        second = memo(folder / f"crop-{n}.json", reread)
        if compare_literal(observed) == compare_literal(plate_literal(second.get("number"))):
            return {
                "plate": observed,
                "reason": "referenced",
                "context": frame["file"],
                "detail": str(file.relative_to(root)),
                "crop": str((folder / f"crop-{n}.png").relative_to(root)),
                "gate": obs["box"],
                "sign": verified_box,
                "pano": pose["pano"],
            }
        reasons.append("blind_read_disagreed")
    return {
        "plate": None,
        "reason": reasons[-1] if reasons else "no_reference_view",
        "context": frames[choices[0]["frame"]]["file"] if choices else None,
    }


def references(root, key):
    directory = root / "reference" / key
    homes = load(directory / "gates.json")
    frames = {f["id"]: f for f in load(root / "cameras" / key / "frames.json")}
    provider = GoogleSurvey(lambda _: None)

    def verify(home):
        memo(
            directory / "proof" / home["id"] / "result.json",
            lambda: reference_read(root, key, home, frames, provider),
        )

    parallel(homes, verify, 6)
    truth = []
    for home in homes:
        result = load(directory / "proof" / home["id"] / "result.json")
        truth.append({**{k: v for k, v in home.items() if k != "observations"}, **result})
    persist(directory / "truth.json", truth)
    print(f"J{key}: {sum(bool(h['plate']) for h in truth)} reference plates / {len(homes)} gates", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["census", "reference"])
    parser.add_argument("work", type=Path)
    parser.add_argument("street", choices=["12", "13"])
    args = parser.parse_args()
    from dotenv import load_dotenv

    load_dotenv(Path.cwd() / ".env.local")
    (census if args.stage == "census" else references)(args.work, args.street)
