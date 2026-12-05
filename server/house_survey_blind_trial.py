"""Run isolated paired episodes with Alamat's production OpenAI camera tools on frozen Street View panoramas."""

import argparse
import fcntl
import math
import random
from collections import Counter
from hashlib import sha256
from pathlib import Path
from threading import BoundedSemaphore, Lock

from house_survey_blind_capture import load, memo, parallel, persist, retry, roads_at
from house_survey_blind_manifest import digest, freeze_pixels, guidance
from house_survey_camera import CameraView, reframe
from house_survey_geometry import image_box
from house_survey_camera_actions import check_camera_action
from house_survey_gate_resolution import paired_plate_reads
from house_survey_google import GoogleSurvey, compare_literal, plate_literal
from house_survey_store import atomic_bytes
from house_survey_search import bounded_fov
from street_view_geometry import SIZE, azimuth, make_pose, pose_id, ray_pixel

GOOGLE_CALLS = {"blind_trial", "native_photo"}
NATIVE_SLOTS = BoundedSemaphore(4)
CACHE_LOCKS = [Lock() for _ in range(97)]


def ray_span(road, case, pose):
    camera = road.geo.local_point(pose["point"])

    def location(point):
        heading = azimuth(camera, road.geo.local_point(point))
        pixel = ray_pixel(pose, heading, 0)
        return round(pixel[0] * 1000 / SIZE) if pixel else None

    return location(case["point"]), [location(p) for p in case["front"]]


def caption(road, case, pose):
    center, edges = ray_span(road, case, pose)
    return (
        f"The designated driveway center projects to horizontal x={center}, with approximate frontage "
        f"edges {edges} on a 0–1000 scale. Follow that gate to its porch. Neighboring driveways may appear."
    )


def candidates(road, case, stops):
    point = road.geo.local_point(case["point"])
    choices = []
    for stop in stops:
        delta = stop["station"] - case["station"]
        if abs(delta) > 24:
            continue
        angle = math.degrees(math.atan2(abs(delta), max(2, abs(case["offset"] - stop["offset"]))))
        if angle > 76:
            continue
        headings = azimuth(road.geo.local_point(stop["point"]), point)
        choices.append(
            {
                **make_pose(stop, headings, 1, 80),
                "viewAngle": round(angle, 1),
                "displacement": round(delta, 1),
            }
        )
    return sorted(choices, key=lambda p: (p["viewAngle"], abs(p["displacement"])))[:4]


def snap(root, provider, pose, native):
    key = sha256((pose_id(pose) + ("native" if native else "static")).encode()).hexdigest()
    location = root / "trial" / "pictures" / key
    with CACHE_LOCKS[int(key[:6], 16) % len(CACHE_LOCKS)]:

        def capture():
            image = None
            if native:
                with NATIVE_SLOTS:
                    image = provider.native_frame(pose)
            source = "native" if image else "static"
            if not image:
                image = retry(lambda: provider.frame(pose, kind="blind_trial"))
            if not image:
                raise RuntimeError("Frozen panorama returned no image")
            path = location.with_suffix(".jpg")
            atomic_bytes(path, image[1])
            return {"file": str(path.relative_to(root)), "source": source}

        return memo(location.with_suffix(".json"), capture)


def direct(provider, stage, images, stations, history, tips):
    observation, action = retry(
        lambda: provider.choose_survey_action(
            role=stage,
            frames=images,
            stations=stations,
            history=history,
            lessons=[{k: v for k, v in t.items() if k != "id"} for t in tips],
        )
    )
    return {"observation": observation.model_dump(), "action": action.model_dump()}


def next_pose(action, options, prior, observation, used):
    kind = action["kind"]
    if kind == "move" and action.get("station") in range(1, len(options) + 1):
        pose = options[action["station"] - 1]
        pose = {**pose, "fov": max(35, min(105, action.get("fov") or 80))}
        if pose_id(pose) not in used:
            return pose, None, False, "move"
    if kind in ("native", "reframe"):
        region = image_box(action.get("region")) or image_box(observation.get("plaque"))
        fov = bounded_fov(action.get("fov"), 15 if observation.get("plaque") else 55)
        if region and (result := reframe(prior, region, fov)):
            pose, focus = result
            if pose_id(pose) not in used:
                return pose, focus, kind == "native", kind
    return None


class TrialBudgetReached(RuntimeError):
    pass


def directed_with_feedback(folder, i, provider, stage, raw, scene, menu, stations, history, action, box,
                           near_front, repairs, limit, root, *, overview=None):
    photos = [(n, view["pose"], view["source"]) for n, view in enumerate(history, 1)]
    previous = history[-1]["pose"]
    actions = []
    while True:
        result = check_camera_action(action, previous, stations, photos, plaque=box,
                                     can_aim=lambda region: near_front(previous, region),
                                     visited={p["pano"] for _, p, _ in photos})
        actions.append({"requested": action, "result": result, "afterPhoto": i})
        if result["status"] == "ready":
            return (result["pose"], result["focus"], result["source"] == "native", action["kind"]), actions, repairs
        if result["status"] == "finished" or repairs >= limit:
            return None, actions, repairs
        frames = [(raw, f"Current photo. {scene}")]
        if (existing := result.get("existingAttempt")) and existing != i:
            frames.append(((root / history[existing - 1]["file"]).read_bytes(), f"Existing photo {existing}."))
        elif overview is not None:
            frames.append((overview.frame[1], "Overview of the designated gate. " + overview.context))
        action = memo(folder / f"correction-{i}-{len(actions)}.json", lambda: retry(
            lambda: provider.repair_camera_action(role=stage, frames=frames, stations=menu,
                                                  requested=action, feedback=result)).model_dump())
        repairs += 1


def check_candidate(root, folder, i, provider, raw, box, observation, scene, overview, *, feedback=False):
    surface, literal = observation["surface"], plate_literal(observation["number"])
    def owner():
        return retry(
            lambda: provider.verify_plate_house(raw, box, scene, overview.frame[1], overview.context)
        )

    match = memo(folder / f"ownership-{i}.json", owner)
    if not match["sameHouse"] or match["surface"] != surface:
        return None, "ownership_uncertain", {}
    crop = folder / f"crop-{i}.png"

    def reread():
        blind, data = retry(lambda: provider.blind_read(raw, box))
        atomic_bytes(crop, data)
        return blind

    blind = memo(folder / f"blind-{i}.json", reread)
    if feedback:
        literal, street, inscription = paired_plate_reads({
            "number": observation["number"], "streetMarking": observation.get("street_marking"),
            "inscription": observation.get("inscription"),
        }, blind)
        record = {"plate": literal, "streetMarking": street, "inscription": inscription}
    else:
        record = {"plate": literal} if compare_literal(literal) == compare_literal(plate_literal(blind.get("number"))) else {}
    if not record.get("plate"):
        return None, "reads_disagree", {}
    return str(crop.relative_to(root)), "confirmed", record


def episode(root, road, case, frames, stops, contract, snapshot, arm, fingerprint):
    folder = root / "trial" / "arms" / arm / case["id"]
    result = folder / "result.json"
    if result.is_file():
        if load(result)["contract"] != fingerprint:
            raise ValueError("Stale result from a different contract")
        return
    comparing = contract["cameraRules"] == "camera-feedback-v1"
    use_feedback = comparing and arm == "B"
    counter = folder / "usage.json"
    accounting = load(counter) if counter.is_file() else {"attempts": {}, "requests": 0, "inputTokens": 0,
                                                            "cachedInputTokens": 0, "outputTokens": 0}
    calls = Counter(accounting["attempts"])

    def dispatch(kind):
        if kind not in GOOGLE_CALLS and contract.get("modelRequestBudget") is not None and sum(
                count for name, count in calls.items() if name not in GOOGLE_CALLS) >= contract["modelRequestBudget"]:
            raise TrialBudgetReached
        calls[kind] += 1
        accounting["attempts"] = dict(calls)
        persist(counter, accounting)

    def used(kind, model, usage):
        for metric, amount in usage.items():
            accounting[metric] += amount
        persist(counter, accounting)

    provider = GoogleSurvey(dispatch)
    provider.usage_sink = used
    if provider.vision_model != contract["model"]:
        raise ValueError("Model does not match the frozen contract")
    options = candidates(road, case, stops)
    previews = []
    for opt in options:
        row = frames[opt["pano"], case["side"]]
        mid, edges = ray_span(road, case, row["pose"])
        if mid is not None and 15 < mid < 985:
            previews.append(
                CameraView(
                    row["pose"], ("jpg", (root / row["file"]).read_bytes()), caption(road, case, row["pose"])
                )
            )
        if len(previews) == contract["previewBudget"]:
            break
    available = snapshot if arm == "B" or comparing else []
    history = []
    result_base = {
        "id": case["id"],
        "arm": arm,
        "contract": fingerprint,
        "model": provider.vision_model,
        "plate": None,
        "predicted": None,
        "crop": None,
        "shots": history,
        "previews": len(previews),
        "reason": "no_visible_pano",
    }
    if not previews:
        persist(result, result_base)
        return

    def near_front(pose, box):
        center, edges = ray_span(road, case, pose)
        if center is None:
            return False
        visible = [center] + [e for e in edges if e is not None]
        lo, hi = min(visible), max(visible)
        return lo - 45 <= (box[0] + box[2]) / 2 <= hi + 45

    tips = guidance(available, "exterior")

    def first():
        pose, focus = retry(lambda: provider.compose_learned_exterior(previews, near_front, tips))
        if not focus and pose["fov"] == 106:
            pose = next(option for option in options if option["pano"] == pose["pano"])
        return {"pose": pose, "focus": focus, "lessons": [t["id"] for t in tips]}

    composed = memo(folder / "composition.json", first)
    pose, focus = composed["pose"], composed["focus"]
    # Keep the original wide context anchored to the independently located gate even after moving.
    overview = next(p for p in previews if p.pose["pano"] == pose["pano"])
    ref = frames[overview.pose["pano"], case["side"]]
    result_base.update(
        overview=ref["file"], overviewCaption=overview.context, compositionLessons=composed["lessons"]
    )
    native, action_name, stage = False, "front", "exterior"
    seen, used_panos = set(), set()
    repairs = 0
    result_base["cameraSteps"] = []
    for i in range(1, contract["photoBudget"] + 1):
        shot = snap(root, provider, pose, native)
        raw = (root / shot["file"]).read_bytes()
        seen.add(pose_id(pose))
        used_panos.add(pose["pano"])
        scene = caption(road, case, pose)
        menu = [
            {
                "station": j,
                "angle": v["viewAngle"],
                "metersAlongStreet": v["displacement"],
                "alreadySeen": v["pano"] in used_panos,
            }
            for j, v in enumerate(options, 1)
        ]
        tips = guidance(available, stage)
        images = [(raw, scene, focus), (overview.frame[1], overview.context, None)]
        past = [{k: v[k] for k in ("action", "stage", "reason")} for v in history[-4:]]
        try:
            decision = memo(folder / f"decision-{i}.json", lambda: direct(provider, stage, images, menu, past, tips))
        except TrialBudgetReached:
            result_base["reason"] = "model_budget"
            break
        observation, action = decision["observation"], decision["action"]
        box = image_box(observation.get("plaque"))
        literal = plate_literal(observation.get("number"))
        reason = observation["state"]
        view = {
            **shot,
            "pose": pose,
            "box": box,
            "action": action_name,
            "requested": action,
            "stage": stage,
            "lessonIds": [t["id"] for t in tips],
            "reason": reason,
            "surface": observation["surface"],
        }
        history.append(view)
        if literal and box and reason == "legible" and observation["surface"] in ("door", "gate"):
            try:
                crop, reason, record = check_candidate(
                    root, folder, i, provider, raw, box, observation, scene, overview, feedback=use_feedback
                )
            except TrialBudgetReached:
                result_base["reason"] = "model_budget"
                break
            view["reason"] = reason
            if crop:
                result_base.update(record, crop=crop, confirmedShot=i, reason=reason)
                break
        result_base["reason"] = reason
        if i == contract["photoBudget"]:
            break
        if use_feedback:
            try:
                directed, actions, repairs = directed_with_feedback(
                    folder, i, provider, stage, raw, scene, menu, options, history, action, box, near_front, repairs,
                    contract["repairBudget"], root, overview=overview
                )
            except TrialBudgetReached:
                result_base["reason"] = "model_budget"
                break
            result_base["cameraSteps"].extend(actions)
        else:
            directed = next_pose(action, options, pose, observation, seen)
        if directed:
            pose, focus, native, action_name = directed
            if observation["surface"] in ("gate", "door") and box:
                stage = observation["surface"]
            continue
        # When the first surface is exhausted, inspect behind the gate from the next real station.
        alternative = next((v for v in options if v["pano"] not in used_panos), None)
        if alternative is None:
            break
        stage = "door" if stage in ("exterior", "gate") else "gate"
        pose, focus, native, action_name = alternative, None, False, "alternate_surface"
    result_base["providerCalls"] = dict(calls)
    result_base["modelUsage"] = {**{k: v for k, v in accounting.items() if k != "attempts"},
                                 "attempts": sum(v for k, v in calls.items() if k not in GOOGLE_CALLS)}
    for shot in history:
        shot["sha256"] = sha256((root / shot["file"]).read_bytes()).hexdigest()
    persist(result, result_base)


def run(root, workers, only=None):
    folder = root / "trial"
    with (folder / ".camera.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("The camera is already running for this trial") from exc
        _run(root, workers, only)


def _run(root, workers, only):
    folder = root / "trial"
    freeze_pixels(root)
    contract = load(folder / "contract.json")
    fingerprint = digest(folder / "contract.json")
    for path, expected in contract["inputs"].items():
        if digest(root / path) != expected:
            raise ValueError("Frozen input changed: " + path)
    roads = roads_at(root)
    stops = {k: load(root / "cameras" / k / "stops.json") for k in roads}
    frames = {
        k: {(r["pose"]["pano"], r["side"]): r for r in load(root / "cameras" / k / "frames.json")}
        for k in roads
    }
    cases = load(folder / "cases.json")
    snapshot = load(folder / "lessons.json")
    pairs = [(c, a) for c in cases if only is None or c["id"] == only for a in ("A", "B")]
    random.Random(120013).shuffle(pairs)

    def work(item):
        case, arm = item
        k = case["street"]
        episode(root, roads[k], case, frames[k], stops[k], contract, snapshot, arm, fingerprint)

    parallel(pairs, work, workers)


if __name__ == "__main__":
    from dotenv import load_dotenv

    load_dotenv(Path.cwd() / ".env.local")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--only")
    args = parser.parse_args()
    run(args.work, args.workers, args.only)
