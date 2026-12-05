"""Estimate the depth of the visible entrance from independent Street View images."""

from math import cos, isfinite, radians, sin, tan

import cv2
import numpy as np

from house_number_vision import open_photo

ROUTE = "/api/addresses/locate-street-entrance"
PLATE_MATCH_ROUTE = "/api/addresses/match-street-plate"
METERS_PER_DEGREE = 111_320


def frame_pose(frame):
    point = frame.get("point", {})
    if not isinstance(point, dict):
        raise ValueError("Invalid street-view position.")
    fields = ((point.get("lng"), -180, 180), (point.get("lat"), -90, 90),
              (frame.get("heading"), 0, 360), (frame.get("pitch"), -40, 40), (frame.get("fov"), 24, 90))
    if any(type(value) not in (int, float) or not isfinite(value) or not low <= value <= high
           for value, low, high in fields):
        raise ValueError("Invalid street-view calibration.")
    return [value for value, _, _ in fields]


def camera_directions(frame, pixels):
    height, width = frame["image"].shape
    heading, pitch, field = frame["angles"]
    focal = width / (2 * tan(field / 2))
    x = (pixels[:, 0] - width / 2) / focal
    y = (height / 2 - pixels[:, 1]) / focal
    forward = cos(pitch) - y * sin(pitch)
    horizontal = np.column_stack((forward * sin(heading) + x * cos(heading),
                                  forward * cos(heading) - x * sin(heading)))
    length = np.linalg.norm(horizontal, axis=1)
    return horizontal / length[:, None], (sin(pitch) + y * cos(pitch)) / length


def cross(a, b):
    return a[..., 0] * b[..., 1] - a[..., 1] * b[..., 0]


def feature_pairs(base, other):
    if any(frame["descriptors"] is None or len(frame["descriptors"]) < 2 for frame in (base, other)):
        return []
    matcher = cv2.BFMatcher(cv2.NORM_L2)
    pairs = matcher.knnMatch(base["descriptors"], other["descriptors"], k=2)
    reverse = {pair[0].queryIdx: pair[0].trainIdx for pair in matcher.knnMatch(other["descriptors"], base["descriptors"], k=2)
               if len(pair) == 2 and pair[0].distance < .8 * pair[1].distance}
    return [pair[0] for pair in pairs if len(pair) == 2 and pair[0].distance < .76 * pair[1].distance
            and reverse.get(pair[0].trainIdx) == pair[0].queryIdx]


def plate_features(frame, sift):
    box = frame.get("box")
    if (not isinstance(box, list) or len(box) != 4
            or any(type(value) not in (int, float) or not isfinite(value) or not 0 <= value <= 1 for value in box)
            or box[0] >= box[2] or box[1] >= box[3]):
        raise ValueError("Invalid street-view plate bounds.")
    with open_photo(frame.get("image"), max_pixels=1_640_000) as photo, photo.convert("L") as gray:
        image = np.asarray(gray)
    height, width = image.shape
    left, top, right, bottom = np.array(box) * [width, height, width, height]
    center = np.array([(left + right) / 2, (top + bottom) / 2], dtype=np.float32)
    radius = np.clip(4 * max(right - left, bottom - top), 65, .35 * min(width, height))
    # Exclude the inscription itself and any keypoint whose descriptor would include it.
    x0, y0 = np.maximum(0, np.floor(center - radius)).astype(int)
    x1, y1 = np.minimum([width, height], np.ceil(center + radius)).astype(int)
    features, descriptors = sift.detectAndCompute(image[y0:y1, x0:x1], None)
    if descriptors is None:
        return None
    pixels = np.array([feature.pt for feature in features], dtype=np.float32) + np.array([x0, y0], dtype=np.float32)
    margins = np.array([max(10, 3 * feature.size) for feature in features])
    keep = ((pixels[:, 0] < left - margins) | (pixels[:, 0] > right + margins)
            | (pixels[:, 1] < top - margins) | (pixels[:, 1] > bottom + margins))
    return {"image": image, "center": center, "pixels": pixels[keep], "descriptors": descriptors[keep]}


def match_street_plate(payload):
    if not isinstance(payload, dict) or set(payload) != {"frames"} or not isinstance(payload["frames"], list):
        raise ValueError("Send two street-view frames with plate bounds.")
    frames = payload["frames"]
    if len(frames) != 2 or not all(isinstance(frame, dict) for frame in frames):
        raise ValueError("Send two street-view frames with plate bounds.")
    sift = cv2.SIFT_create(nfeatures=900)
    base, other = [plate_features(frame, sift) for frame in frames]
    if base is None or other is None or np.array_equal(base["image"], other["image"]):
        return {"status": "needs_views"}
    matches = feature_pairs(base, other)
    if len(matches) < 8:
        return {"status": "needs_views"}
    first = np.array([base["pixels"][match.queryIdx] for match in matches])
    second = np.array([other["pixels"][match.trainIdx] for match in matches])
    plane, mask = cv2.findHomography(first, second, cv2.RANSAC, 2.5)
    if plane is None or mask is None:
        return {"status": "needs_views"}
    inliers = mask.ravel().astype(bool)
    if inliers.sum() < 8 or np.mean(inliers) < .55:
        return {"status": "needs_views"}
    try:
        inverse = np.linalg.inv(plane)
    except np.linalg.LinAlgError:
        return {"status": "needs_views"}
    for origin, target, samples, transform in ((base, other, first, plane), (other, base, second, inverse)):
        center = origin["center"]
        hull = cv2.convexHull(samples[inliers])
        if cv2.pointPolygonTest(hull, tuple(map(float, center)), True) < 2:
            return {"status": "needs_views"}
        projected = transform @ [*center, 1]
        if not np.isfinite(projected).all() or abs(projected[2]) < 1e-8 \
                or np.linalg.norm(projected[:2] / projected[2] - target["center"]) > 4:
            return {"status": "needs_views"}
    return {"status": "matched"}


def points_from_pair(base, other):
    matches = feature_pairs(base, other)
    if not matches:
        return np.empty((0, 3)), np.empty((0, 2))
    first = np.array([base["pixels"][match.queryIdx] for match in matches])
    second = np.array([other["pixels"][match.trainIdx] for match in matches])
    return intersect_pixels(base, other, first, second)


def intersect_pixels(base, other, first, second):
    a, va = camera_directions(base, first)
    b, vb = camera_directions(other, second)
    direction = cross(a, b)
    separation = other["point"] - base["point"]
    with np.errstate(divide="ignore", invalid="ignore"):
        depth_a = cross(separation, b) / direction
        depth_b = cross(separation, a) / direction
        rise_a = depth_a * va
        rise_b = depth_b * vb
    low, high = 2.5, 28
    good = (abs(direction) >= sin(radians(12))) & (depth_a >= low) & (depth_a <= high) & (depth_b >= low) & (depth_b <= high)
    if np.count_nonzero(good) < 5:
        return np.empty((0, 3)), np.empty((0, 2))
    elevation = rise_a[good] - rise_b[good]
    bias = np.median(elevation)
    consistent = (abs(elevation - bias) <= .65) & (abs(bias) <= 2.5)
    indices = np.flatnonzero(good)[consistent]
    measured = a[indices] * depth_a[indices, None]
    return np.column_stack((measured, rise_a[indices])), first[indices]


def project_pixels(frame, xy, z):
    height, width = frame["image"].shape
    heading, pitch, field = frame["angles"]
    focal = width / (2 * tan(field / 2))
    x, y = (xy - frame["point"]).T
    forward = x * sin(heading) + y * cos(heading)
    depth = forward * cos(pitch) + z * sin(pitch)
    with np.errstate(divide="ignore", invalid="ignore"):
        u = width / 2 + focal * (x * cos(heading) - y * sin(heading)) / depth
        v = height / 2 - focal * (z * cos(pitch) - forward * sin(pitch)) / depth
    return u, v, depth


def supported_depth(samples, normal, tangent, shape):
    points = np.concatenate([points for points, _ in samples])
    pixels = np.concatenate([pixels for _, pixels in samples])
    height, width = shape
    depths = points[:, :2] @ normal
    focus = abs(pixels[:, 0] / width - .5)
    useful = (focus <= .33) & (pixels[:, 1] >= height * .38) & (pixels[:, 1] <= height * .86) & (depths >= 2.5) & (depths <= 19)
    points, depths, focus = points[useful], depths[useful], focus[useful]
    if len(points) < 5:
        return None
    weights = (1 - 2.6 * focus) ** 2
    regions = abs(depths[:, None] - depths[None, :]) <= .8
    best = regions[np.argmax(regions @ weights)]
    depth = np.median(depths[best])
    alternatives = regions[(abs(depths - depth) > 2.4)] @ weights
    support = int(np.count_nonzero(best))
    if support < 5 or np.ptp(points[best, :2] @ tangent) < 1.25 or np.any(alternatives > (best @ weights) * .8):
        return None
    if support < 8 and (np.ptp(depths[best]) > .7 or np.ptp(points[best, :2] @ tangent) < 2):
        return None
    return depth, support


def plane_matches(base, other, normal):
    """Look for a front surface that reproduces lower-facade detail in the other view."""
    height, width = base["image"].shape
    columns = np.arange(round(width * .21), round(width * .79), 2)
    rows = np.arange(round(height * .35), round(height * .83), 2)
    grid = len(rows), len(columns)
    xs, ys = np.meshgrid(columns, rows)
    angles, rises = camera_directions(base, np.column_stack((xs.ravel(), ys.ravel())))
    reference = base["image"][np.ix_(rows, columns)].astype(np.float32)
    smooth = lambda image: cv2.GaussianBlur(image, (0, 0), 3)
    reference -= smooth(reference)
    weights = np.clip(abs(reference) / 8, 0, 2)
    weights *= 1 - .65 * abs(xs / width - .5) / .29
    results = []
    for depth in np.arange(3.0, 16.1, .4):
        distance = depth / (angles @ normal)
        xy = angles * distance[:, None]
        z = rises * distance
        best = None
        for offset in (-.8, -.4, 0, .4, .8):
            u, v, reach = project_pixels(other, xy, z - offset)
            h, w = other["image"].shape
            valid = ((reach > 2) & (u > 4) & (u < w - 4) & (v > 4) & (v < h * .92)).reshape(grid)
            if np.count_nonzero(valid) < .48 * valid.size:
                continue
            projected = cv2.remap(other["image"], u.reshape(grid).astype(np.float32), v.reshape(grid).astype(np.float32),
                                  cv2.INTER_LINEAR).astype(np.float32)
            projected -= smooth(projected)
            mask = valid & (weights > .25)
            if np.count_nonzero(mask) < 150:
                continue
            first, second = reference[mask] * weights[mask], projected[mask] * weights[mask]
            agreement = np.linalg.norm(first) * np.linalg.norm(second)
            if agreement > 0:
                score = float(first @ second / agreement) * (.65 + .35 * np.mean(valid))
                if best is None or score > best:
                    best = score
        if best is not None:
            results.append((float(depth), best))
    return results


def entrance_depth(frames):
    base, *alternates = frames
    displacements = np.array([other["point"] for other in alternates])
    _, _, axes = np.linalg.svd(displacements, full_matrices=False)
    tangent = axes[0]
    normal = np.array([-tangent[1], tangent[0]])
    heading = base["angles"][0]
    forward = np.array([sin(heading), cos(heading)])
    if normal @ forward < 0:
        normal = -normal
    if normal @ forward < .58:
        return None

    direct = [points_from_pair(base, other) for other in alternates]
    estimate = supported_depth(direct, normal, tangent, base["image"].shape)
    if estimate is not None:
        depth, support = estimate
        return forward * depth / (normal @ forward), support

    estimates = []
    for other in alternates:
        scores = plane_matches(base, other, normal)
        if not scores:
            continue
        depth, score = max(scores, key=lambda entry: entry[1])
        competing = max((value for distance, value in scores if abs(distance - depth) > 1.6), default=0)
        if score > .22 and score - competing > .075:
            estimates.append((depth, score))
    if not estimates or max(depth for depth, _ in estimates) - min(depth for depth, _ in estimates) > 2:
        return None
    depth, _ = max(estimates, key=lambda entry: entry[1])
    return forward * depth / (normal @ forward), None


def estimate_street_entrance(payload):
    if not isinstance(payload, dict) or set(payload) != {"frames"} or not isinstance(payload["frames"], list):
        raise ValueError("Send only calibrated street-view frames.")
    if not 2 <= len(payload["frames"]) <= 3 or not all(isinstance(frame, dict) for frame in payload["frames"]):
        raise ValueError("Send two or three views of one entrance.")
    frames = []
    sift = cv2.SIFT_create(nfeatures=1200)
    origin_lng, origin_lat, *_ = frame_pose(payload["frames"][0])
    scale = np.array([METERS_PER_DEGREE * cos(radians(origin_lat)), METERS_PER_DEGREE])
    if scale[0] < 1_000:
        return {"status": "needs_views"}
    for frame in payload["frames"]:
        lng, lat, heading, pitch, field = frame_pose(frame)
        point = np.array([lng - origin_lng, lat - origin_lat]) * scale
        distance = np.linalg.norm(point)
        if frames and (not 3 <= distance <= 24 or any(np.linalg.norm(point - known["point"]) < 3 for known in frames)):
            continue
        with open_photo(frame.get("image"), max_pixels=1_640_000) as photo:
            image = np.asarray(photo.convert("L"))
        if any(np.array_equal(image, known["image"]) for known in frames):
            continue
        mask = np.zeros(image.shape, dtype=np.uint8)
        mask[round(image.shape[0] * .24):round(image.shape[0] * .91), :] = 255
        features, descriptors = sift.detectAndCompute(image, mask)
        frames.append({"point": point, "angles": tuple(map(radians, (heading, pitch, field))), "image": image,
                       "pixels": [feature.pt for feature in features], "descriptors": descriptors})
    estimate = entrance_depth(frames) if len(frames) >= 2 else None
    if estimate is None:
        return {"status": "needs_views"}
    position, matches = estimate
    lng, lat = position / scale + [origin_lng, origin_lat]
    return {"status": "estimated", "point": {"lng": float(lng), "lat": float(lat)},
            **({"matches": matches} if matches is not None else {})}
