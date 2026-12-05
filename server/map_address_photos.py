"""Read visible door numbers from local, georeferenced facade photos."""

import json
import logging
import sqlite3
from contextlib import closing
from functools import lru_cache
from math import isfinite
from pathlib import Path

from PIL import Image, ImageOps
from shapely.geometry import MultiLineString, Point

from address_postcodes import tokens
from address_resolver import matches_pilot_coverage, read_pilot, registry_path, resolve_match, valid_number
from entrance_review import survey_area
from facade_index import lookup_batch, preview
from local_house_ocr import find_local_number
from map_address_registry import facade_fits_entrance, registered_door_evidence

ROUTE = "/api/addresses/photo-search"
PHOTO_DIR = Path(__file__).resolve().parent.parent / ".addresses" / "street-photos"
LOG = logging.getLogger(__name__)


def recorded_view(value, road):
    if not isinstance(value, dict) or set(value) != {"point", "heading", "pitch", "zoom"}:
        return None
    point = value["point"]
    if not isinstance(point, dict) or set(point) != {"lng", "lat"}:
        return None
    if any(type(item) not in (int, float) or not isfinite(item) for item in [
        point["lng"], point["lat"], value["heading"], value["pitch"], value["zoom"],
    ]):
        return None
    if not -90 <= value["pitch"] <= 90 or not 0 <= value["zoom"] <= 5:
        return None
    if not -180 <= point["lng"] <= 180 or not -90 <= point["lat"] <= 90:
        return None
    return value if road.distance(Point(point["lng"], point["lat"])) * 111_320 <= 12 else None


@lru_cache(maxsize=256)
def read_photo(path, modified_ns, street):
    try:
        with Image.open(path) as photo:
            if not 100 <= photo.width <= 4096 or not 100 <= photo.height <= 4096:
                return None
            image = ImageOps.exif_transpose(photo).convert("RGB")
        # A second view compensates for vertically compressed lettering on low-angle shots.
        stretched = image.resize((image.width, round(image.height * 1.5)), Image.Resampling.BICUBIC)
        for view in (image, stretched):
            reading = find_local_number(view, street=street)
            if reading:
                number, bounds, _ = reading
                scale = image.height / view.height
                x0, y0, x1, y1 = bounds
                return number, preview(image, (x0, y0 * scale, x1, y1 * scale))
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    return None


def verified_result(coverage, names, number, indexed):
    path = registry_path()
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        pilot = read_pilot(db)
        if not pilot or not matches_pilot_coverage(pilot[0], coverage):
            return None
        matches = [(name, resolve_match(db, pilot[0], (entry["name"], number)))
                   for name in names for entry in pilot[1] if tokens(name) in entry["names"]]
        resolved = [(name, item) for name, item in matches if item["status"] == "resolved"]
        if len(resolved) > 1 or any(item.get("reason") == "conflicting_records" for _, item in matches):
            return {"status": "ambiguous", "scanned": 0}
        if not resolved:
            return None
        name, item = resolved[0]
        verified = {"status": "verified", "street": name, "scanned": 0,
                    **{key: item[key] for key in ("addressId", "entrance", "approachStreet", "evidence")}}
        row = db.execute("SELECT street, verification FROM addresses WHERE id=?", (item["addressId"],)).fetchone()
        if row:
            evidence = registered_door_evidence(db, json.loads(row[1]), pilot, row[0], number, item["addressId"], include_photo=True)
            verified.update({field: value for field, value in evidence.items() if value})
        if not verified.get("facade") and indexed and indexed["status"] == "matched" and indexed["street"] == name and indexed.get("facade"):
            try:
                fits = facade_fits_entrance(db, item["addressId"], item["entrance"], indexed["entrance"])
            except (sqlite3.Error, KeyError, TypeError, ValueError) as error:
                LOG.warning("Indexed facade could not be checked against verified gates: %s", type(error).__name__)
            else:
                if fits:
                    verified["facade"] = indexed["facade"]
        return verified


def search_address_photos(payload, directory=PHOTO_DIR):
    # Older map pages send this marker and can be refreshed independently of the service.
    if (not isinstance(payload, dict) or payload.keys() - {"indexedOnly"} != {"street", "houseNumber", "postcode"}
            or payload.get("indexedOnly", True) is not True):
        raise ValueError("Send the street, house number and postcode.")
    street, number = payload["street"], payload["houseNumber"]
    coverage, streets, roads, _, _ = survey_area()
    if not isinstance(number, str) or not valid_number(number.lower()):
        raise ValueError("Invalid house number.")
    number = number.upper()
    names = {item["name"] for item in streets if street is None or item["name"] == street}
    if payload["postcode"] != coverage["postcode"] or not names:
        return {"status": "not_found", "scanned": 0}
    try:
        indexed = lookup_batch(street, number, coverage["postcode"])
    except (sqlite3.Error, OSError, ValueError) as error:
        LOG.warning("Facade index lookup unavailable: %s", type(error).__name__)
        indexed = None
    try:
        verified = verified_result(coverage, names, number, indexed)
    except (sqlite3.Error, OSError, ValueError) as error:
        LOG.warning("Official entrance lookup unavailable: %s", type(error).__name__)
        verified = None
    if verified:
        if not street and indexed and (indexed["status"] == "ambiguous" or indexed.get("street", verified.get("street")) != verified.get("street")):
            return {"status": "ambiguous", "scanned": 0}
        return verified
    if indexed and (indexed["status"] == "ambiguous" or street and indexed["status"] == "matched"):
        return indexed
    paths = {name: MultiLineString([item["coordinates"] for item in roads if item["name"] == name]) for name in names}
    found = []
    scanned = 0
    for sidecar in sorted(directory.glob("*.json")):
        try:
            if sidecar.stat().st_size > 4096:
                continue
            record = json.loads(sidecar.read_text())
            if not isinstance(record, dict) or not isinstance(name := record.get("street"), str) or name not in paths:
                continue
            if (record.get("permission") not in ("owned", "licensed")
                    or not isinstance(record.get("source"), str) or not record["source"].strip()):
                continue
            view = recorded_view(record.get("viewpoint"), paths[name])
            photo = sidecar.with_suffix(".png")
            if not photo.is_file():
                photo = sidecar.with_suffix(".jpg")
            if not view or photo.is_symlink() or photo.stat().st_size > 8_000_000:
                continue
            scanned += 1
            reading = read_photo(photo, photo.stat().st_mtime_ns, name)
            if reading is None:
                continue
            observed, proof = reading
            if observed == number:
                found.append((name, view, {"source": record["source"], "photos": [proof]}))
        except (OSError, ValueError):
            continue
    counts = {"scanned": scanned}
    if indexed and indexed["status"] == "matched":
        if any(name != indexed["street"] for name, _, _ in found):
            return {"status": "ambiguous", **counts}
        return indexed
    if len(found) == 1:
        name, view, plate = found[0]
        return {"status": "matched", **counts, "street": name, "viewpoint": view, "plate": plate}
    if found:
        return {"status": "ambiguous", **counts}
    return {"status": "not_found", **(indexed or {}), **counts}
