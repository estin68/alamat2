"""Resolve abbreviated pilot addresses before any door investigation."""
import logging
import os
import re
from urllib.parse import urlsplit

from address_country import outside_malaysia
from address_postcodes import POSTCODE, tokens
from address_resolver import NUMBER_MARKERS, address_text, valid_number
from entrance_review import survey_area
from house_number_vision import VisionError, ask_vision, before_model_dispatch, object_schema
from map_address_search import search_map_address

LOG = logging.getLogger(__name__)
FIELDS = ("houseNumber", "postcode", "locality", "street", "city", "state")
SCHEMA = object_schema({field: {"type": ["string", "null"]} for field in FIELDS})
PROMPT = ("Extract the literal fields of the Malaysian address. Copy contiguous text from the input. "
          "Use null for missing fields. Do not expand abbreviations, infer streets or use outside knowledge. "
          "A Taman or a locality fragment is not a street. Keep the street's numeric suffix separate from the door number.")


def uses_literal_fields(words, parts):
    # Each field must account for its own tokens. This prevents a street suffix
    # from also being accepted as a door number, or a conflicting place being dropped.
    used = set()
    for part in sorted(parts, key=len, reverse=True):
        for i in range(len(words) - len(part) + 1):
            span = range(i, i + len(part))
            if words[i:i + len(part)] == part and used.isdisjoint(span):
                used.update(span)
                break
        else:
            return False
    return all(i in used or word in {"no", "nombor", "malaysia", "my"} for i, word in enumerate(words))


def lookup_public_street(query, names, key):
    from openai import OpenAI

    before_model_dispatch()
    try:
        with OpenAI(api_key=key, timeout=5, max_retries=0) as client:
            response = client.responses.create(
                model=os.environ.get("ALAMAT_AGENT_MODEL", "gpt-5.4-mini"), store=False,
                tools=[{"type": "web_search"}], tool_choice={"type": "web_search"},
                max_output_tokens=800,
                instructions=("Find public references connecting the supplied street wording to a canonical street. "
                              "Write one cited line per match, including the exact canonical street name. "
                              "Do not infer any match. Return no matches if no public reference supports the wording."),
                input=f"Street wording and locality: {query}\nCanonical streets: {', '.join(names)}",
            )
        links = {}
        for item in response.output:
            if item.type != "message":
                continue
            for content in item.content:
                if content.type != "output_text":
                    continue
                # Attribute a link only to the street named on the citation's line.
                for citation in content.annotations:
                    if citation.type != "url_citation":
                        continue
                    url = citation.url
                    parsed = urlsplit(url)
                    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                        continue
                    start = content.text.rfind("\n", 0, citation.start_index) + 1
                    end = content.text.find("\n", citation.end_index)
                    line = content.text[start:end if end != -1 else None]
                    matches = [name for name in names if re.search(rf"\b{re.escape(name)}\b", line, re.I)]
                    if len(matches) == 1:
                        links.setdefault(matches[0], {"url": url, "title": citation.title[:120] or parsed.hostname})
        return links
    except Exception as error:
        LOG.info("Public street search unavailable: %s", type(error).__name__)
        return {}


def investigate_address_scope(value, *, run_paid=None):
    address = address_text(value)
    result = search_map_address({"address": address})
    if result["status"] != "outside_survey" and result.get("reason") not in {"unknown_street", "unrecognized_address_parts"}:
        return result
    if outside_malaysia(address, None):
        return result

    coverage, *_ = survey_area()
    words = tokens(address)
    if [word for word in words if POSTCODE.fullmatch(word)] != [coverage["postcode"]]:
        return result
    locality = tokens(coverage["locality"])
    short = locality[-1:]
    if short[0] not in words:
        return result

    key = os.environ.get("OPENAI_API_KEY", "").strip()
    fallback = search_map_address({"address": address}, locality_alias=short)
    if fallback["status"] == "candidates":
        fallback = {**fallback, "normalizedInput": True, "requireStreetChoice": not fallback["streetSpecified"]}
    else:
        fallback = result
    if not key:
        return fallback
    def enrich():
        return enrich_scope(address, words, coverage, locality, short, key, fallback, result)

    return run_paid(enrich, fallback) if run_paid else enrich()


def enrich_scope(address, words, coverage, locality, short, key, fallback, result):
    try:
        fields = ask_vision(key, os.environ.get("ALAMAT_AGENT_MODEL", "gpt-5.4-mini"),
                            "alamat_address_parts", SCHEMA, [{"type": "input_text", "text": f"{PROMPT}\n\n{address}"}],
                            300, timeout=4)
        parts = {field: tokens(fields[field] or "") for field in FIELDS}
    except (VisionError, ValueError, KeyError, TypeError, AttributeError):
        return fallback

    marked = [words[i + 1:i + 2] for i, word in enumerate(words) if word in NUMBER_MARKERS]
    if (len(parts["houseNumber"]) != 1 or not valid_number(parts["houseNumber"][0])
            or parts["postcode"] != (coverage["postcode"],) or parts["locality"] not in (short, locality)
            or (marked and marked != [parts["houseNumber"]])
            or NUMBER_MARKERS.intersection(parts["street"])
            or not uses_literal_fields(words, [part for part in parts.values() if part])):
        return fallback
    if fallback["status"] == "candidates" and fallback["streetSpecified"]:
        return fallback
    query = " ".join((parts["houseNumber"][0], coverage["locality"], coverage["postcode"], *parts["city"], *parts["state"]))
    candidates = search_map_address({"address": query})
    if candidates["status"] != "candidates":
        return result
    if not parts["street"]:
        return {**candidates, "normalizedInput": True, "requireStreetChoice": True}
    if parts["street"][0] not in {"jalan", "lorong", "lrg", "persiaran", "lebuh"}:
        return fallback
    names = [candidate["street"] for candidate in candidates["candidates"]]
    hints = lookup_public_street(" ".join((*parts["street"], coverage["locality"], coverage["postcode"])), names, key)
    for candidate in candidates["candidates"]:
        if candidate["street"] in hints:
            candidate["publicSource"] = hints[candidate["street"]]
    candidates["candidates"].sort(key=lambda candidate: "publicSource" not in candidate)
    return {**candidates, "normalizedInput": True, "requireStreetChoice": True}
