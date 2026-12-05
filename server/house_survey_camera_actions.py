"""Validate a directed camera action before making a Street View request."""

from math import floor, isfinite

from house_survey_camera import MIN_ZOOM_FOV, reframe
from house_survey_geometry import image_box
from street_view_geometry import angular_gap, pose_id


MAX_CAMERA_REPAIRS = 2


def bounded_fov(value, default, minimum=MIN_ZOOM_FOV):
    return max(minimum, min(120, value)) if value is not None and isfinite(value) else default


def similar_view(a, b):
    return (a["pano"] == b["pano"] and angular_gap(a["heading"], b["heading"]) < 2.5
            and abs(a["pitch"] - b["pitch"]) < 2.5 and max(a["fov"], b["fov"]) < 1.24 * min(a["fov"], b["fov"]))


def minimum_wider_fov(pose, region, requested):
    # Check integer angles because the camera can report and reliably request them.
    return next((fov for fov in range(floor(requested) + 1, 121) if reframe(pose, region, fov)), None)


def check_camera_action(action, current, stations, previous, *, plaque=None, can_aim=None,
                        move_source="static", visited=(), near_duplicates=False):
    """Return a proposed capture, an archived frame, or actionable feedback."""
    kind = action.get("kind")
    if kind == "finish_surface":
        return {"status": "finished"}
    if kind == "move":
        station = action.get("station")
        if not isinstance(station, int) or not 1 <= station <= len(stations):
            return {"status": "rejected", "reason": "unknown_station"}
        base = stations[station - 1]
        pose = {**base, "fov": bounded_fov(action.get("fov"), base["fov"], minimum=35)}
        focus, source = None, move_source
    elif kind in ("reframe", "native"):
        region = image_box(action.get("region")) or image_box(plaque)
        if not region:
            return {"status": "rejected", "reason": "missing_region"}
        alternate = image_box(plaque)
        if alternate == region or (alternate and can_aim and not can_aim(alternate)):
            alternate = None
        if can_aim and not can_aim(region):
            return {"status": "rejected", "reason": "outside_house",
                    **({"plaqueRegion": alternate} if alternate else {})}
        fov = bounded_fov(action.get("fov"), current["fov"])
        adjustment = reframe(current, region, fov)
        if not adjustment:
            return {"status": "rejected", "reason": "outside_frame", "checkedFov": fov,
                    "minimumFov": minimum_wider_fov(current, region, fov),
                    **({"plaqueRegion": alternate} if alternate else {})}
        pose, focus = adjustment
        source = "native" if kind == "native" else "static"
    else:
        return {"status": "rejected", "reason": "unknown_action"}

    for attempt, prior, prior_source in previous:
        if pose_id(prior) == pose_id(pose) or (
                near_duplicates and prior_source == source and similar_view(prior, pose)):
            return {"status": "reused", "reason": "same_view", "existingAttempt": attempt}
    if kind == "move" and pose["pano"] in visited:
        return {"status": "rejected", "reason": "visited_station"}
    return {"status": "ready", "pose": pose, "focus": focus, "source": source}
