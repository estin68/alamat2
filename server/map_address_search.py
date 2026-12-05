"""Find street and house-number evidence in the local map survey."""

import json
import logging
import re
import sqlite3
from contextlib import closing

from shapely.geometry import MultiLineString, Polygon

from address_country import outside_malaysia
from address_postcodes import tokens
from address_resolver import (address_text, entrance_location_current, matches_pilot_coverage, parse, read_pilot,
                              registry_path, span_matches, street_matches)
from entrance_review import street_reference, survey_area
from facade_index import facade_references

LOG = logging.getLogger(__name__)


def official_references(coverage, street, *, include_footprints=False):
    path = registry_path()
    if not path.is_file():
        return {}, set()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        pilot = read_pilot(db)
        if not pilot or not matches_pilot_coverage(pilot[0], coverage):
            return {}, set()
        names = [entry["name"] for entry in pilot[1] if tokens(street) in entry["names"]]
        if len(names) != 1:
            return {}, set()
        rows = db.execute("SELECT id, number, verification FROM addresses WHERE street = ? ORDER BY number", names)
        checked = {}
        counts = set()
        conflicts = set()
        for address_id, number, verification in rows:
            if number in counts:
                conflicts.add(number)
                checked.pop(number, None)
                continue
            counts.add(number)
            if not verification:
                continue
            verified = json.loads(verification)
            if not entrance_location_current(path, verified, number):
                continue
            entrance = verified["entrance"]
            checked[number] = {
                "number": number, "point": [entrance["lng"], entrance["lat"]], "source": "verified",
                "addressId": address_id, "approachStreet": verified["approachStreet"],
            }
            if verified.get("viewpoint"):
                checked[number]["viewpoint"] = verified["viewpoint"]
            if include_footprints and verified.get("footprint"):
                checked[number]["footprint"] = verified["footprint"]
    return checked, conflicts


def entrance_references(coverage, street, *, official=None, include_footprints=False):
    try:
        references = facade_references(street, coverage["postcode"])
    except (sqlite3.Error, OSError, ValueError) as error:
        LOG.warning("Facade entrance references unavailable: %s", type(error).__name__)
        references = []
    try:
        if official is not None:
            checked, conflicts = official
        elif include_footprints:
            checked, conflicts = official_references(coverage, street, include_footprints=True)
        else:
            checked, conflicts = official_references(coverage, street)
    except (sqlite3.Error, OSError, ValueError) as error:
        LOG.warning("Official entrance references unavailable: %s", type(error).__name__)
        return references
    return [
        *[item for item in references if item["number"] not in checked and item["number"] not in conflicts],
        *checked.values(),
    ]


def street_evidence(name, number, roads, references):
    paths = [item["coordinates"] for item in roads if item["name"] == name]
    center = MultiLineString(paths).interpolate(.5, normalized=True)
    same_street = [reference for reference in references if reference["street"] == name]
    scope = {
        "street": name, "paths": paths, "roadPoint": [center.x, center.y],
        "references": [{"number": item["houseNumber"], "point": item["coordinates"]} for item in same_street],
    }
    direct = street_reference(same_street, name, number)
    if direct and direct["houseNumber"] == number:
        return {**scope, "point": direct["coordinates"], "observed": number}

    # A numbering range is a street clue. Keep the map centered on surveyed evidence.
    numeric = int(number) if number.isascii() and number.isdigit() else None
    parity = numeric % 2 if numeric is not None else None
    comparable = [reference for reference in same_street if reference["houseNumber"].isdigit()
                  and int(reference["houseNumber"]) % 2 == parity]
    nearby = street_reference(comparable, name, number)
    numbers = sorted({int(reference["houseNumber"]) for reference in comparable})
    span = [numbers[0], numbers[-1]] if numeric is not None and numbers and numbers[0] < numeric < numbers[-1] else None
    return {
        **scope, "point": nearby["coordinates"] if nearby else scope["roadPoint"],
        **({"reference": nearby["houseNumber"]} if nearby else {}),
        **({"numberRange": span} if span else {}),
    }


def numbered_street_aliases(streets, locality):
    prefix = ("jalan", *tokens(locality.removeprefix("Taman ")))
    pairs = []
    for street in streets:
        names = street["names"]
        name = names[0]
        if name[:-1] == prefix and name[-1].isdigit():
            street = {**street, "names": [*names, ("jalan", name[-1])]}
        pairs.append(street)
    return pairs


def buildings_near_street(road, buildings):
    nearby = road.buffer(.00032)
    return [ring for ring in buildings if nearby.intersects(Polygon(ring))]


def search_map_address(payload, *, locality_alias=None):
    if not isinstance(payload, dict) or set(payload) != {"address"}:
        raise ValueError("Send one address.")
    address = address_text(payload["address"])
    coverage, streets, roads, buildings, references = survey_area()
    if locality_alias:
        coverage = {**coverage, "names": [*coverage["names"], locality_alias]}
    words = tokens(address)
    locality = span_matches(words, coverage["names"])
    if locality:
        streets = numbered_street_aliases(streets, coverage["locality"])
    if not locality and not street_matches(words, streets, locality, allow_typo=True):
        return {"status": "outside_survey"}
    if outside_malaysia(address, None):
        return {"status": "needs_clarification", "reason": "unsupported_country"}
    parsed = parse(address, coverage, streets, allow_missing_street=True, allow_street_scope=True, require_postcode=True)
    if isinstance(parsed, dict):
        return {"status": "outside_survey"} if parsed.get("reason") == "missing_house_number" else parsed
    street, number = parsed
    names = [street] if street else [item["name"] for item in streets]
    candidates = [street_evidence(name, number, roads, references) for name in names]
    for candidate in candidates:
        name = candidate["street"]
        paths = MultiLineString(candidate["paths"])
        intersections = paths.intersection(MultiLineString([road["coordinates"] for road in roads if road["name"] != name]))
        parts = getattr(intersections, "geoms", [intersections])
        candidate["junctions"] = [[point.x, point.y] for point in parts if point.geom_type == "Point" and not point.is_empty]
        candidate["buildings"] = buildings_near_street(paths, buildings)
        candidate["entranceReferences"] = [
            {key: ref[key] for key in ("number", "point", "source")} for ref in entrance_references(coverage, name)
        ]

    def order(candidate):
        suffix = re.search(r" ([0-9]+)$", candidate["street"])
        return ("observed" not in candidate, "numberRange" not in candidate, "reference" not in candidate,
                int(suffix[1]) if suffix else 0, candidate["street"])

    return {
        "status": "candidates", "houseNumber": number, "streetSpecified": street is not None,
        **{key: coverage[key] for key in ("postcode", "locality", "city", "state")},
        "candidates": sorted(candidates, key=order),
    }
