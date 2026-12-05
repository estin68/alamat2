"""Country scope shared by checking, resolution, and claim intake."""

import json
import re
import unicodedata
from functools import cache
from pathlib import Path

MY = "MY"
COUNTRY_MESSAGE = "Alamat supports Malaysian addresses only."
COUNTRY_REQUIRED = "Include a recognised Malaysian postcode or locality."
COUNTRY_BLOCKS = {"unsupported_country", "country_unverified"}
LOCATION_PREFIXES = {
    "jalan", "jln", "lorong", "lrg", "taman", "tmn", "kampung", "persiaran",
    "psn", "lebuh", "lebuhraya", "lengkok", "lingkaran", "leboh",
}
POSTAL_TAIL = re.compile(r"[a-z0-9]*[0-9][a-z0-9]*")


class CountryScopeError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(COUNTRY_MESSAGE if code == "unsupported_country" else COUNTRY_REQUIRED)


def country_code(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z]{2}", value.strip()):
        raise ValueError("Use a two-letter countryCode.")
    return value.strip().upper()


def country_words(text):
    return tuple(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold()))


@cache
def region_names():
    raw = json.loads((Path(__file__).parent / "data" / "region-names.json").read_text(encoding="utf-8"))
    names = {country_words(name): code for code, values in raw.items() for name in values}
    names.update({
        ("my",): MY, ("mys",): MY,
        ("usa",): "US", ("u", "s", "a"): "US", ("united", "states", "of", "america"): "US",
        ("uk",): "GB", ("uae",): "AE", ("sg",): "SG", ("sgp",): "SG", ("us",): "US",
        ("s", "pore"): "SG", ("hong", "kong"): "HK", ("macau",): "MO", ("macao",): "MO",
    })
    return names


def address_regions(address):
    names = region_names()
    chunks = [country_words(chunk) for chunk in re.split(r"[,;\n]", address)]
    regions = set()
    for words in chunks:
        if words[:1] == ("country",) and len(words) == 2 and re.fullmatch(r"[a-z]{2}", words[1]):
            regions.add(words[1].upper())
        # Country may precede a postal code, e.g. Singapore 238823.
        if words and words[-1].isdigit():
            words = words[:-1]
        if words in names:
            regions.add(names[words])
        elif words[:1] == ("country",) and words[1:] in names:
            regions.add(names[words[1:]])
    # Also handle a country at the end of a single-line address. Skip names
    # immediately following a road or neighbourhood prefix, e.g. Jalan Thailand.
    if chunks:
        tail = chunks[-1]
        for _ in range(2):
            if not tail or not POSTAL_TAIL.fullmatch(tail[-1]):
                break
            tail = tail[:-1]
        for length in range(min(len(tail), 8), 0, -1):
            name = tail[-length:]
            if name not in names:
                continue
            before = tail[:-length]
            if not before or (before[-1] not in LOCATION_PREFIXES and (
                len(name) > 1 or len(name[0]) > 3 or name == ("my",) or any(word.isdigit() for word in before)
            )):
                regions.add(names[name])
            break
    return regions


def outside_malaysia(address, declared=None):
    return bool((declared is not None and declared != MY) or address_regions(address) - {MY})
