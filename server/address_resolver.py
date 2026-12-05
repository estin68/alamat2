"""Resolve Malaysian pilot addresses against an operator-reviewed registry."""

import json
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from address_country import LOCATION_PREFIXES, country_code, outside_malaysia
from address_postcodes import POSTCODE, known_postcode_places, matches_postcode_places, postcode_index, tokens

ROUTE = "/v1/addresses/resolve"
HOUSE_NUMBER = re.compile(r"[0-9]{1,8}[a-z]?", re.ASCII)
NUMBER_MARKERS = {"no", "nombor"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS pilot (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    coverage TEXT NOT NULL,
    streets TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS addresses (
    id TEXT PRIMARY KEY NOT NULL,
    street TEXT NOT NULL,
    number TEXT NOT NULL,
    verification TEXT
);
CREATE INDEX IF NOT EXISTS addresses_by_street_number ON addresses (street, number);
CREATE TABLE IF NOT EXISTS alamat_codes (
    address_id TEXT PRIMARY KEY NOT NULL,
    code TEXT UNIQUE NOT NULL,
    street TEXT NOT NULL,
    number TEXT NOT NULL
);
"""


def registry_path():
    default = Path(__file__).resolve().parent.parent / ".addresses" / "registry.sqlite3"
    return Path(os.environ.get("ALAMAT_ADDRESS_DB") or default).expanduser()


def valid_number(token):
    return HOUSE_NUMBER.fullmatch(token) is not None


def span_matches(words, names):
    return {
        (start, start + len(name))
        for name in names
        for start in range(len(words) - len(name) + 1)
        if words[start:start + len(name)] == name
    }


def one_edit(left, right):
    if min(len(left), len(right)) < 4 or not left.isalpha() or not right.isalpha():
        return False
    if len(left) == len(right):
        differences = [i for i, pair in enumerate(zip(left, right)) if pair[0] != pair[1]]
        if len(differences) == 1:
            return True
        if len(differences) == 2:
            first, last = differences
            return last == first + 1 and left[first:last + 1] == right[first:last + 1][::-1]
        return False
    short, long = sorted((left, right), key=len)
    return len(long) == len(short) + 1 and any(long[:i] + long[i + 1:] == short for i in range(len(long)))


def within_locality(start, end, locality_spans):
    return any(first <= start and end <= last for first, last in locality_spans)


def street_matches(words, streets, locality_spans, allow_typo):
    matches = [
        (start, end, street["name"])
        for street in streets
        for start, end in span_matches(words, street["names"])
        if not within_locality(start, end, locality_spans)
    ]
    if not matches and allow_typo:
        for street in streets:
            for name in street["names"]:
                for start in range(len(words) - len(name) + 1):
                    end = start + len(name)
                    if within_locality(start, end, locality_spans):
                        continue
                    differences = [(a, b) for a, b in zip(words[start:end], name) if a != b]
                    if len(differences) == 1 and one_edit(*differences[0]):
                        matches.append((start, end, street["name"]))
    unique = set(matches)
    return {
        (start, end, name) for start, end, name in unique
        if not any(other_start <= start and end <= other_end and (start, end) != (other_start, other_end)
                   for other_start, other_end, _ in unique)
    }


def clarification(reason, question):
    return {"status": "needs_clarification", "reason": reason, "question": question}


def parse(address, coverage, streets, *, allow_missing_street=False, allow_street_scope=False, require_postcode=False,
          allow_area_scope=False):
    words = tokens(address)
    localities = [tuple(name) for name in coverage["names"]]
    locality_spans = span_matches(words, localities)
    marked_positions = {i + 1 for i, word in enumerate(words) if word in NUMBER_MARKERS}
    postcode_positions = {i for i, word in enumerate(words) if word == coverage["postcode"] and i not in marked_positions}
    matches = street_matches(words, streets, locality_spans, bool(locality_spans or postcode_positions or allow_street_scope))
    if len(matches) > 1:
        return clarification("ambiguous_street", "Which street is the house on?")
    start, end, street = next(iter(matches), (0, 0, None))
    # A locality alias can also be part of a street name. Only use independent spans.
    locality_positions = {
        i for first, last in locality_spans if last <= start or first >= end
        for i in range(first, last)
    }
    has_postcode = any(not start <= i < end for i in postcode_positions)
    has_street_scope = allow_street_scope and street is not None
    remaining = [(i, word) for i, word in enumerate(words)
                 if not start <= i < end and i not in locality_positions and word not in {"malaysia", "my"}]
    postcodes = {word for i, word in remaining if i not in marked_positions and POSTCODE.fullmatch(word)}
    if postcodes - {coverage["postcode"]}:
        if locality_positions or has_postcode or has_street_scope:
            return clarification("conflicting_postcode", "What is the correct postcode for this address?")
        return {"status": "not_found", "reason": "out_of_coverage"}
    remaining = [(i, word) for i, word in remaining if i in marked_positions or word not in postcodes]
    numbers = [(i, word) for i, word in remaining if valid_number(word)]
    if require_postcode and (numbers or allow_area_scope) and not has_postcode:
        return clarification("missing_postcode", "What is the five-digit postcode for this address?")
    unknown = [(index, word) for index, word in remaining if not valid_number(word) and word not in NUMBER_MARKERS]
    if not locality_positions and not has_postcode and not has_street_scope:
        if street or not unknown or LOCATION_PREFIXES.intersection(word for _, word in unknown):
            return clarification("missing_pilot_area", "What is the Taman or postcode?")
        return {"status": "not_found", "reason": "out_of_coverage"}
    if unknown:
        # Keep words on either side of the street, door number or postcode in separate groups.
        parts = []
        previous = -2
        for index, word in unknown:
            if index != previous + 1:
                parts.append([])
            parts[-1].append(word)
            previous = index
        parts = tuple(tuple(part) for part in parts)
        by_code, places = postcode_index()
        if matches_postcode_places(parts, by_code.get(coverage["postcode"], ())):
            unknown = []
        elif known_postcode_places(parts, places):
            return clarification("postcode_locality_mismatch", "Can you confirm the city, state and postcode?")
    if street is None and unknown:
        return clarification("unknown_street", "What is the full street name?")
    if unknown:
        return clarification("unrecognized_address_parts", "Can you confirm the street, Taman and postcode?")
    if not numbers:
        if allow_area_scope and (street or locality_positions) and not marked_positions:
            return street, None
        return clarification("missing_house_number", "What is the house number on the gate?")
    # Multiple leftover numbers may be a road suffix, lot number or an inconsistent house number.
    if len(numbers) != 1 or (marked_positions and marked_positions != {numbers[0][0]}):
        return clarification("ambiguous_house_number", "Which number is the full house number on the gate?")
    if street is None and not allow_missing_street:
        return clarification("missing_street", "Which street is the house on?")
    return street, numbers[0][1].upper()


def address_text(address):
    if not isinstance(address, str) or not 1 <= len(address) <= 500 or not tokens(address):
        raise ValueError("address must contain address text of up to 500 characters")
    return address.strip()


def resolve_address(payload, path):
    if not isinstance(payload, dict) or set(payload) - {"address", "countryCode"}:
        raise ValueError("Use address and optional countryCode.")
    address = address_text(payload.get("address"))
    declared = country_code(payload["countryCode"]) if "countryCode" in payload else None
    if outside_malaysia(address, declared):
        return {"status": "not_found", "reason": "unsupported_country"}
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        pilot = read_pilot(db)
        if pilot is None:
            raise sqlite3.OperationalError("Registry has no imported pilot")
        coverage, streets = pilot
        return resolve_match(db, coverage, parse(address, coverage, streets))


def canonical_address(coverage, street, number):
    return {
        "houseNumber": number, "street": street, "locality": coverage["locality"],
        "postcode": coverage["postcode"], "countryCode": "MY",
    }


def matches_pilot_coverage(registered, scope):
    return (registered["postcode"] == scope["postcode"]
            and list(tokens(scope["locality"])) in registered["names"])


def street_name_owners(streets):
    owners = {}
    for street in streets:
        canonical = tokens(street["name"])
        for name in street["names"]:
            owners.setdefault(tuple(name), set()).add(canonical)
    return owners


def read_pilot(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pilot'").fetchone():
        return None
    pilot = db.execute("SELECT coverage, streets FROM pilot WHERE id = 1").fetchone()
    if pilot is None:
        return None
    coverage, streets = map(json.loads, pilot)
    for street in streets:
        street["names"] = [tuple(name) for name in street["names"]]
    return coverage, streets


def entrance_location_current(database, checked, number):
    proof = checked.get("surveyProof") or {}
    if proof.get("method") == "household_survey_review":
        from house_survey_registry import current_proof
        return current_proof(checked, number)
    estimated = proof.get("method") == "operator_photo_feedback" and proof.get("locationMethod") == "plate_ray_to_satellite_cell"
    paired = proof.get("method") == "google_independent_views" and proof.get("evidence")
    if not (estimated or paired):
        return True
    path = database.execute("PRAGMA database_list").fetchone()[2] if isinstance(database, sqlite3.Connection) else database
    if estimated:
        from google_survey_jobs import current_photo_review_location
        return bool(path and current_photo_review_location(Path(path), checked, number))
    from google_survey_jobs import independent_photo_evidence_current
    return not path or independent_photo_evidence_current(Path(path), proof)


def resolve_match(db, coverage, parsed):
    if isinstance(parsed, dict):
        return parsed
    street, number = parsed
    rows = db.execute(
        "SELECT id, verification FROM addresses WHERE street = ? AND number = ? LIMIT 2",
        (street, number),
    ).fetchall()
    if not rows:
        return {"status": "not_found", "reason": "no_match"}
    canonical = canonical_address(coverage, street, number)
    if len(rows) > 1:
        return {"status": "needs_verification", "reason": "conflicting_records", "address": canonical}
    address_id, verification = rows[0]
    if verification is None:
        return {"status": "needs_verification", "reason": "entrance_or_approach_unverified", "address": canonical}
    checked = json.loads(verification)
    if not entrance_location_current(db, checked, number):
        return {"status": "needs_verification", "reason": "entrance_location_pending", "address": canonical}
    result = {"status": "resolved", "addressId": address_id, "address": canonical,
              **{name: checked[name] for name in ("entrance", "approachStreet", "evidence")}}
    # Older pilot databases remain readable before their next import or first claim.
    if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'alamat_codes'").fetchone():
        code = db.execute("SELECT code FROM alamat_codes WHERE address_id = ?", (address_id,)).fetchone()
        if code:
            result["alamatCode"] = code[0]
    return result
