"""Check Malaysian checkout addresses without publishing entrance data."""

import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx

from address_country import COUNTRY_BLOCKS, COUNTRY_MESSAGE, COUNTRY_REQUIRED, MY, address_regions, country_code, outside_malaysia
from address_postcodes import POSTCODE, known_postcode_places, matches_postcode_places, postcode_index, tokens
from address_resolver import NUMBER_MARKERS, clarification, parse, read_pilot, span_matches, valid_number
from google_access import google_paused

CHECK_ROUTE = "/v1/addresses/check"
GOOGLE_URL = "https://addressvalidation.googleapis.com/v1:validateAddress"
STREET_WORDS = {"jalan", "lorong", "persiaran", "lebuh", "lebuhraya", "lengkok", "lingkaran", "leboh", "lrg", "psn"}
SITE_POSTCODE_REASONS = {
    "missing_house_number": "houseNumber",
    "ambiguous_house_number": "houseNumber",
    "missing_street": "street",
    "ambiguous_street": "street",
    "unknown_street": "street",
    "conflicting_postcode": "postcode",
    "postcode_locality_mismatch": "postcode",
    "missing_pilot_area": "address",
    "pilot_city_mismatch": "city",
    "pilot_state_mismatch": "state",
}
GOOGLE_FIELDS = {
    "street_number": "houseNumber", "route": "street", "postal_code": "postcode",
    "locality": "city", "administrative_area_level_1": "state", "subpremise": "address",
}
COMPONENT_CHANGES = ("inferred", "spellCorrected", "replaced")


def issue(field, code, message):
    return {"field": field, "code": code, "message": message}


def result(status, issues=(), *, source="local", suggestion=None):
    response = {"status": status, "source": source, "issues": list(issues)}
    if suggestion:
        response["suggestedAddress"] = suggestion
    return response


def input_fields(payload):
    limits = {"address": 500, "postcode": 20, "city": 100, "state": 100, "countryCode": 2}
    if not isinstance(payload, dict) or not payload.keys() <= limits.keys() | {"mode"}:
        raise ValueError("Send address text and optional postcode, city, state, countryCode and mode.")
    values = {}
    for field, limit in limits.items():
        value = payload.get(field, "")
        if not isinstance(value, str) or len(value) > limit:
            raise ValueError(f"{field} must be text of up to {limit} characters.")
        values[field] = value.strip()
    if not tokens(values["address"]):
        raise ValueError("Enter an address.")
    if "countryCode" in payload:
        values["countryCode"] = country_code(values["countryCode"])
    mode = payload.get("mode", "quick")
    if mode not in ("quick", "submit"):
        raise ValueError("mode must be quick or submit.")
    return values, mode


def possible_postcodes(address, places):
    # Treat a free-text number as a postcode only with a postal delimiter or a named place.
    words = tokens(address)
    chunks = [tokens(chunk) for chunk in re.split(r"[,;\n]", address)]
    codes = set()
    for index, word in enumerate(words):
        if not POSTCODE.fullmatch(word) or index == 0 or words[index - 1] in NUMBER_MARKERS | STREET_WORDS:
            continue
        following = words[index + 1:]
        if any(following[:len(place)] == place for place in places) or any(chunk == (word,) for chunk in chunks[1:]):
            codes.add(word)
    return codes


def postal_issues(fields):
    by_code, places = postcode_index()
    explicit = fields["postcode"]
    embedded = possible_postcodes(fields["address"], places)
    if explicit and not POSTCODE.fullmatch(explicit):
        return [issue("postcode", "invalid_postcode", "Enter a five-digit Malaysian postcode.")]
    if len(embedded | ({explicit} if explicit else set())) > 1:
        return [issue("postcode", "conflicting_postcode", "Which postcode is correct?")]
    code = explicit or next(iter(embedded), "")
    if not code:
        return []
    pairs = by_code.get(code)
    if not pairs:
        return [issue("postcode", "postcode_not_listed", "Check this postcode. It is absent from the Malaysian postcode directory.")]
    city, state = tokens(fields["city"]), tokens(fields["state"])
    if (city or state) and not any(
        (not city or city == known_city) and (not state or state == known_state)
        for known_city, known_state in pairs
    ):
        field = "city" if city and not any(city == known_city for known_city, _ in pairs) else "state"
        return [issue(field, "postcode_locality_mismatch", "Check that the postcode, city and state match.")]
    words = tokens(fields["address"])
    tail = words[words.index(code) + 1:] if code in words else ()
    if tail and tail[-1] in ("my", "malaysia"):
        tail = tail[:-1]
    if tail and known_postcode_places((tail,), places) and not matches_postcode_places((tail,), pairs):
        return [issue("postcode", "postcode_locality_mismatch", "Check that the postcode, city and state match.")]
    return []


def pilot_check(fields, path):
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
            pilot = read_pilot(db)
    except sqlite3.Error:
        return None
    if pilot is None:
        return None
    return pilot_match(fields, *pilot)


def pilot_match(fields, coverage, streets):
    text = " ".join(part for part in (fields["address"], fields["postcode"]) if part)
    parsed = parse(text, coverage, streets)
    if isinstance(parsed, dict):
        if parsed["reason"] != "missing_pilot_area":
            return parsed
        words = tokens(fields["address"])
        if not any(span_matches(words, street["names"]) for street in streets):
            return {"status": "not_found", "reason": "out_of_coverage"} if malaysia_context(fields, None) else parsed
    city, state = tokens(fields["city"]), tokens(fields["state"])
    if city or state:
        pairs = postcode_index()[0].get(coverage["postcode"], ())
        if city and not any(city == known_city for known_city, _ in pairs):
            return clarification("pilot_city_mismatch", "Can you confirm the city and postcode?")
        if state and not any(state == known_state and (not city or city == known_city)
                             for known_city, known_state in pairs):
            return clarification("pilot_state_mismatch", "Can you confirm the state and postcode?")
    return parsed


def malaysia_context(fields, pilot):
    by_code, places = postcode_index()
    words = tokens(fields["address"])
    if words and words[-1] in {"malaysia", "my", "mys"}:
        words = words[:-1]
    if tokens(fields["city"] or fields["state"]) in places:
        return True
    if any(words[-len(place):] == place for place in places):
        return True
    postcode = fields["postcode"]
    embedded = possible_postcodes(fields["address"], places)
    if STREET_WORDS.intersection(words) and (postcode in by_code or embedded & by_code.keys()):
        return True
    for index, word in enumerate(words):
        if word in embedded and any(
            city and words[index + 1:index + 1 + len(city)] == city for city, _ in by_code.get(word, ())
        ):
            return True
    return isinstance(pilot, tuple) or (isinstance(pilot, dict) and pilot.get("reason") == "missing_house_number")


def country_issue(code):
    return issue("countryCode", code, COUNTRY_MESSAGE if code == "unsupported_country" else COUNTRY_REQUIRED)


def inspect_country(fields, path):
    if outside_malaysia(fields["address"], fields["countryCode"] or None) or any(
        outside_malaysia(fields[field]) for field in ("city", "state") if fields[field]
    ):
        return "unsupported_country", None
    pilot = pilot_check(fields, path)
    if not malaysia_context(fields, pilot):
        return "country_unverified", pilot
    return None, pilot


def quick_check(fields, pilot):
    issues = postal_issues(fields)
    reason = pilot.get("reason") if isinstance(pilot, dict) else None
    if issues and not (issues[0]["code"] == "postcode_not_listed" and reason == "conflicting_postcode"):
        severity = "fix" if issues[0]["code"] in ("invalid_postcode", "conflicting_postcode") else "confirm"
        return result(severity, issues)
    if isinstance(pilot, tuple):
        return result("ok")
    if reason in SITE_POSTCODE_REASONS:
        return result("fix", [issue(SITE_POSTCODE_REASONS[reason], reason, pilot["question"])])

    words = tokens(fields["address"])
    marked = any(word in NUMBER_MARKERS and valid_number(words[index + 1])
                 for index, word in enumerate(words[:-1]))
    first_street = next((index for index, word in enumerate(words) if word in STREET_WORDS), None)
    leading = valid_number(words[0]) and not POSTCODE.fullmatch(words[0])
    only_number = len(words) == 1 and leading or len(words) == 2 and marked
    if first_street is None and only_number:
        return result("fix", [issue("street", "missing_street", "Enter the street name.")])
    if first_street == 0 and not marked:
        codes, places = postcode_index()
        postal = possible_postcodes(fields["address"], places)
        separate_number = any(
            len(chunk) == 1 and valid_number(chunk[0]) and chunk[0] not in codes and chunk[0] not in postal
            for chunk in map(tokens, re.split(r"[,;\n]", fields["address"])[1:])
        )
        end_of_street = next((i for i, word in enumerate(words) if word == "taman" or word in postal), len(words))
        road_numbers = sum(valid_number(word) for word in words[1:end_of_street])
        if not separate_number and road_numbers < 2 and ("taman" in words or postal or fields["postcode"]):
            return result("fix", [issue("houseNumber", "missing_house_number", "Enter the house number on the gate.")])
    if first_street is None or not (leading or marked) or first_street == len(words) - 1:
        return result("unverified")
    return result("ok")


def google_check(fields, key):
    address = {"regionCode": "MY", "addressLines": [fields["address"]]}
    for field, target in (("postcode", "postalCode"), ("city", "locality"), ("state", "administrativeArea")):
        if fields[field]:
            address[target] = fields[field]
    with httpx.Client(timeout=2, trust_env=False, follow_redirects=False) as client:
        response = client.post(GOOGLE_URL, headers={"X-Goog-Api-Key": key}, json={"address": address})
        response.raise_for_status()
        checked = response.json()["result"]
    verdict = checked["verdict"]
    postal = checked["address"]
    region = (postal.get("postalAddress") or {}).get("regionCode")
    proposed = postal.get("formattedAddress", "")
    components = postal.get("addressComponents") or []
    missing_types = postal.get("missingComponentTypes") or []
    countries = [component for component in components if component.get("componentType") == "country"]
    country_names = [str((component.get("componentName") or {}).get("text") or "") for component in countries]
    if (region and region != MY) or any(
        isinstance(value, str) and outside_malaysia(value) for value in (proposed, *country_names)
    ):
        return result("fix", [country_issue("unsupported_country")], source="google")
    if region != MY or not countries or "country" in missing_types or any(
        MY not in address_regions(name) for name in country_names
    ) or any(
        component.get("confirmationLevel") != "CONFIRMED" or any(component.get(flag) for flag in COMPONENT_CHANGES)
        for component in countries
    ):
        return result("unverified", [country_issue("country_unverified")], source="google")

    missing = [issue(GOOGLE_FIELDS[kind], "missing_component", "Enter this address component.")
               for kind in missing_types if kind in GOOGLE_FIELDS]
    corrections = []
    number_confirmed = False
    for component in components:
        kind = component.get("componentType")
        level = component.get("confirmationLevel")
        number_confirmed |= kind == "street_number" and level == "CONFIRMED"
        changed = any(component.get(flag) for flag in COMPONENT_CHANGES)
        unconfirmed = level == "UNCONFIRMED_AND_SUSPICIOUS"
        if kind in GOOGLE_FIELDS and (unconfirmed or changed):
            corrections.append(issue(GOOGLE_FIELDS[kind], "confirm_component", "Confirm this address component."))
    if missing:
        return result("fix", missing + corrections, source="google")
    if corrections or any(verdict.get(flag) for flag in (
            "hasInferredComponents", "hasReplacedComponents", "hasSpellCorrectedComponents")):
        return result("confirm", corrections or [issue("address", "confirm_address", "Review the suggested address.")],
                      source="google", suggestion=postal.get("formattedAddress"))
    if (verdict.get("addressComplete") and not verdict.get("hasUnconfirmedComponents")
            and number_confirmed and verdict.get("validationGranularity") in ("PREMISE", "SUB_PREMISE")):
        return result("ok", source="google")
    return result("unverified", [issue("address", "postal_unconfirmed", "This address needs further confirmation.")],
                  source="google")


def check_address(payload, path, reserve_google):
    fields, mode = input_fields(payload)
    country, pilot = inspect_country(fields, path)
    if country == "unsupported_country":
        return result("fix", [country_issue(country)])
    local = quick_check(fields, pilot)
    if country == "country_unverified":
        local["issues"].append(country_issue(country))
        if local["status"] == "ok":
            local["status"] = "unverified"
    key = os.environ.get("GOOGLE_ADDRESS_VALIDATION_API_KEY", "").strip()
    locality_mismatch = any(item["code"] == "postcode_locality_mismatch" for item in local["issues"])
    if google_paused() or mode == "quick" or not key or reserve_google is None or local["status"] == "fix" or locality_mismatch:
        return local
    if reserve_google():
        try:
            online = google_check(fields, key)
            if any(item["code"] in COUNTRY_BLOCKS for item in online["issues"]):
                return online
            if country == "country_unverified" and online["status"] != "ok":
                return local
            if local["status"] != "confirm" or online["status"] in ("fix", "confirm"):
                return online
            return local
        except (httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError):
            pass
    local["issues"].append(issue("address", "google_unavailable", "Online validation is unavailable. Review your address."))
    if local["status"] == "ok":
        local["status"] = "unverified"
    return local
