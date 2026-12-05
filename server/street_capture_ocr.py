"""Prepare authorized local street captures for the facade investigation."""

import json
import re
from math import isfinite

from PIL import Image
from shapely.geometry import Point

PHOTO = re.compile(r"streetview/photos/[0-9]{6,}_[\w-]+\.(?:jpg|png)", re.ASCII)


def street_captures(root, street, road):
    """Prefer the highest resolution copy of each on-street camera."""
    root = root.resolve()
    stops = {}
    for manifest in sorted(root.glob("aleph-*/streetview/photos.geojson")):
        try:
            if not manifest.resolve().is_relative_to(root) or manifest.stat().st_size > 4_000_000:
                continue
            geojson = json.loads(manifest.read_text())
        except (OSError, ValueError):
            continue
        features = geojson.get("features") if isinstance(geojson, dict) else None
        if not isinstance(features, list):
            continue
        metadata = geojson.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        for item in features:
            properties = item.get("properties") if isinstance(item, dict) else None
            if not isinstance(properties, dict) or properties.get("path_name") != street or properties.get("status") != "saved":
                continue
            properties = {**metadata, **properties}
            source = properties.get("source")
            if (properties.get("permission") not in ("owned", "licensed") or not isinstance(source, str)
                    or not source.strip() or len(source) > 180 or not isinstance(properties.get("capturedAt"), str)):
                continue
            filename, pano = properties.get("filename"), properties.get("pano_id")
            if not isinstance(filename, str) or not PHOTO.fullmatch(filename) or not isinstance(pano, str) or not pano:
                continue
            sphere = properties.get("projection") == "equirectangular"
            camera_fields = ("panorama_heading", "road_heading") if sphere else ("heading", "pitch", "fov")
            lng, lat, width, *angles = (properties.get(key) for key in ("lon", "lat", "width", *camera_fields))
            if any(type(value) not in (float, int) or not isfinite(value) for value in (lng, lat, width, *angles)):
                continue
            if not -180 <= lng <= 180 or not -90 <= lat <= 90 or not 100 <= width <= 8192:
                continue
            point = Point(lng, lat)
            if road.distance(point) * 111_320 > 8 or (not sphere and not 10 <= properties["fov"] <= 120):
                continue
            photo = manifest.parent.parent / filename
            try:
                if not photo.resolve().is_relative_to(root) or not photo.is_file() or photo.stat().st_size > 30_000_000:
                    continue
            except OSError:
                continue
            key = (pano, "sphere" if sphere else properties["heading"] % 360)
            if key not in stops or stops[key][2]["width"] < width:
                stops[key] = road.project(point), photo, properties
    return sorted(stops.values(), key=lambda stop: stop[0])


def frontage_views(image, properties):
    width, height = image.size
    origin = properties["panorama_heading"]
    span = round(width * 58 / 360)
    top, bottom = round(height * .45), round(height * .66)
    for side in (-90, 90):
        for offset in (-36, 0, 36):
            center = properties["road_heading"] + side + offset
            left = round((center - origin + 180) * width / 360 - span / 2) % width
            end = left + span
            frame = image.crop((left, top, min(end, width), bottom))
            if end > width:
                wrapped = Image.new("RGB", (span, bottom - top))
                wrapped.paste(frame)
                wrapped.paste(image.crop((0, top, end - width, bottom)), (width - left, 0))
                frame = wrapped
            yield frame, left, top
