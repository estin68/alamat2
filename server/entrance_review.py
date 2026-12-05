"""Match surveyed streets and validate resident-submitted entrance evidence."""

import base64
import binascii
import json
import re
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps
from shapely.geometry import MultiLineString, Point

from address_checker import pilot_match
from address_postcodes import tokens
from address_resolver import canonical_address, matches_pilot_coverage, span_matches

PHOTO_MAX_BYTES = 8 * 1024 * 1024
EVIDENCE_MAX_BODY = 12_000_000
PICK_RADIUS = 0.0004  # About 44 metres in Seremban at the scale of this map.
AREA_FILE = Path(__file__).with_name("data") / "desa-temiang-roads.json"
STREET_INVENTORY = AREA_FILE.with_name("taman-desa-temiang-70200-inventory.geojson")
REFERENCE_NUMBER_GAP = 8
FOCUS_GUTTER = (0.00065, 0.00036)


class EntranceEvidenceError(ValueError):
    pass


@lru_cache(maxsize=1)
def survey_area():
    data = json.loads(AREA_FILE.read_text())
    names = {road["name"] for road in data["roads"] if road["id"] in data["streetviewRoadIds"] and road["name"]}
    inventory = json.loads(STREET_INVENTORY.read_text())["features"]
    additional = [feature for feature in inventory if feature["properties"]["kind"] == "road"
                  and feature["properties"]["name"] and feature["properties"]["name"] not in names]
    roads = list(data["roads"])
    ids = {str(road["id"]) for road in roads}
    for feature in additional:
        name, identity = feature["properties"]["name"], feature["id"]
        if identity not in ids:
            roads.append({"id": identity, "name": name, "coordinates": feature["geometry"]["coordinates"]})
            ids.add(identity)
        names.add(name)
    coverage = {**{key: data[key] for key in ("locality", "postcode", "city", "state")},
                "names": [tokens(data["locality"])]}
    aliases = {road["name"]: road["aliases"] for road in roads if road.get("aliases")}
    streets = [{"name": name, "names": [tokens(label) for label in (name, *aliases.get(name, ()))],
                **({"aliases": aliases[name]} if name in aliases else {})} for name in sorted(names)]
    return coverage, streets, roads, data.get("buildings", []), data.get("streetReferences", [])


@lru_cache(maxsize=128)
def survey_street_names(name):
    """Canonical survey geometry and locally documented names for the same road."""
    words = tokens(name)
    for street in survey_area()[1]:
        names = (street["name"], *street.get("aliases", ()))
        if any(tokens(label) == words for label in names):
            return names
    return (name,)


def surveyed_address(fields):
    coverage, streets, *_ = survey_area()
    locality = coverage["names"]
    words = tokens(fields["address"])
    if not span_matches(words, locality):
        return None
    if any(fields[key] and tokens(fields[key]) != tokens(coverage[key]) for key in ("postcode", "city", "state")):
        return None
    parsed = pilot_match(fields, coverage, streets)
    if not isinstance(parsed, tuple) or not span_matches(words, [tokens(parsed[0])]):
        return None
    return {**canonical_address(coverage, *parsed), "city": coverage["city"], "state": coverage["state"]}


def street_reference(references, street, house_number):
    if not house_number or not (number := re.fullmatch(r"([0-9]{1,8})[A-Z]?", house_number)):
        return None
    numeric = int(number[1])
    # Numeric proximity selects an orientation landmark. It does not interpolate a gate or assume street numbering order.
    candidates = [(abs(int(item["houseNumber"]) - numeric), item) for item in references if item["street"] == street]
    candidates.sort(key=lambda item: item[0])
    if (not candidates or candidates[0][0] > REFERENCE_NUMBER_GAP
            or len(candidates) > 1 and candidates[0][0] == candidates[1][0]):
        return None
    landmark = candidates[0][1]
    return {"kind": "street_reference", **{key: landmark[key] for key in ("houseNumber", "coordinates", "observedAt")}}


def street_map(street, house_number=None, *, verified_entrance=None):
    _, _, roads, buildings, references = survey_area()
    target = [road["coordinates"] for road in roads if road["name"] == street]
    shape = MultiLineString(target)
    location = street_reference(references, street, house_number)
    if verified_entrance:
        location = {"kind": "verified_entrance", "houseNumber": house_number,
                    "coordinates": [verified_entrance["lng"], verified_entrance["lat"]]}
        # A verified gate can open onto an approach road alongside the postal street.
        shape = shape.union(Point(location["coordinates"]))
    overview = {
        "bounds": list(shape.buffer(PICK_RADIUS).bounds),
        "roads": [{"name": road["name"], "target": road["name"] == street, "coordinates": road["coordinates"]}
                  for road in roads],
        "buildings": buildings,
    }
    if location:
        lng, lat = location["coordinates"]
        dx, dy = FOCUS_GUTTER
        overview.update(location=location, focusBounds=[lng - dx, lat - dy, lng + dx, lat + dy])
    return overview


def verified_street_map(address, entrance, pilot):
    coverage, streets, *_ = survey_area()
    registered_coverage, registered_streets = pilot
    if not matches_pilot_coverage(registered_coverage, coverage):
        return None
    names = next((street["names"] for street in registered_streets if street["name"] == address["street"]), [])
    matches = [street["name"] for street in streets if set(street["names"]).intersection(names)]
    if len(matches) == 1:
        return street_map(matches[0], address["houseNumber"], verified_entrance=entrance)
    return None


def evidence_pin(street, value):
    if not isinstance(value, dict) or set(value) != {"lat", "lng"} or any(
        type(value[axis]) not in (int, float) or not -limit <= value[axis] <= limit
        for axis, limit in (("lat", 90), ("lng", 180))
    ):
        raise EntranceEvidenceError("Place a pin on the map to mark your entrance.")
    roads = survey_area()[2]
    target = MultiLineString([road["coordinates"] for road in roads if road["name"] == street])
    if target.is_empty or target.distance(Point(value["lng"], value["lat"])) > PICK_RADIUS:
        raise EntranceEvidenceError("Move the pin closer to the highlighted street.")
    return {key: round(coordinate, 6) for key, coordinate in value.items()}


def evidence_photo(value):
    if not isinstance(value, str) or len(value) > 4 * ((PHOTO_MAX_BYTES + 2) // 3):
        raise EntranceEvidenceError("Choose a JPEG, PNG or WebP photo up to 8 MB.")
    try:
        data = base64.b64decode(value, validate=True)
        if len(data) > PHOTO_MAX_BYTES:
            raise ValueError
        with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as image:
            if image.width * image.height > 25_000_000 or getattr(image, "n_frames", 1) != 1:
                raise ValueError
            image = ImageOps.exif_transpose(image)
            image.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
            output = BytesIO()
            clean = image.convert("RGB")
            clean.info.clear()
            clean.save(output, "WEBP", quality=88)
            return output.getvalue()
    except (binascii.Error, OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise EntranceEvidenceError("Choose a readable JPEG, PNG or WebP photo up to 8 MB.") from None
