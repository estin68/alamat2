"""Local metre coordinates and the square perspective camera used by Street View surveys."""
import math
from math import cos, radians

from shapely import transform
from shapely.geometry import Polygon

SIZE = 640


def project_road(road, buildings):
    west, south, east, north = road.bounds
    lng, lat = (west + east) / 2, (south + north) / 2
    east_scale = 111_320 * cos(radians(lat))

    def project(x, y, z=None):
        return (x - lng) * east_scale, (y - lat) * 111_320

    def coordinate(point):
        return {"lng": lng + point.x / east_scale, "lat": lat + point.y / 111_320}

    footprints = [Polygon(ring) for ring in buildings]
    return transform(road, project, interleaved=False), project, coordinate, [
        transform(shape, project, interleaved=False) for shape in footprints if shape.is_valid
    ]


def angular_gap(a, b):
    return abs((a - b + 180) % 360 - 180)


def azimuth(a, b):
    return math.degrees(math.atan2(b.x - a.x, b.y - a.y)) % 360


def image_ray(pose, x, y):
    """Return calibrated yaw and elevation through a pixel of this square perspective image."""
    f = SIZE / (2 * math.tan(math.radians(pose["fov"]) / 2))
    lateral, up = (x - SIZE / 2) / f, (SIZE / 2 - y) / f
    pitch = math.radians(pose["pitch"])
    forward = math.cos(pitch) - up * math.sin(pitch)
    rise = math.sin(pitch) + up * math.cos(pitch)
    return ((pose["heading"] + math.degrees(math.atan2(lateral, forward))) % 360,
            math.degrees(math.atan2(rise, math.hypot(forward, lateral))))


def ray_pixel(pose, heading, elevation):
    delta = math.radians(heading - pose["heading"])
    pitch, el = math.radians(pose["pitch"]), math.radians(elevation)
    forward = math.cos(el) * math.cos(delta)
    z = forward * math.cos(pitch) + math.sin(el) * math.sin(pitch)
    if z <= 0:
        return None
    f = SIZE / (2 * math.tan(math.radians(pose["fov"]) / 2))
    return (SIZE / 2 + f * math.cos(el) * math.sin(delta) / z,
            SIZE / 2 - f * (math.sin(el) * math.cos(pitch) - forward * math.sin(pitch)) / z)


def pose_id(pose):
    return f"{pose['pano']}:{pose['heading']:.1f}:{pose['pitch']:.1f}:{pose['fov']:.1f}"


def make_pose(stop, heading, pitch, fov):
    return {**stop, "heading": round(heading % 360, 1), "pitch": round(max(-42, min(35, pitch)), 1), "fov": fov}
