"""Shared Malaysian postcode data and address tokenization."""

import csv
import re
import unicodedata
from functools import cache
from pathlib import Path

POSTCODE = re.compile(r"[0-9]{5}")
POSTCODES = Path(__file__).parent / "data" / "my-postcodes.csv"
ABBREVIATIONS = {"jln": "jalan", "tmn": "taman"}
STATE_ALIASES = {
    ("negeri", "sembilan"): (("nsdk",), ("n", "s", "d", "k"), ("negeri", "sembilan", "darul", "khusus")),
}


def tokens(text):
    words = re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold())
    return tuple(ABBREVIATIONS.get(word, word) for word in words)


@cache
def postcode_rows():
    with POSTCODES.open(encoding="utf-8-sig", newline="") as source:
        return tuple((row["postcode"], row["city"], row["state"]) for row in csv.DictReader(source)
                     if POSTCODE.fullmatch(row["postcode"]))


@cache
def shipping_regions():
    by_code = {}
    for code, city, state in postcode_rows():
        if city and state:
            by_code.setdefault(code, set()).add((city, state))
    return {code: next(iter(pairs)) for code, pairs in by_code.items() if len(pairs) == 1}


@cache
def postcode_index():
    by_code = {}
    for code, city_label, state_label in postcode_rows():
        city, state = tokens(city_label), tokens(state_label)
        pairs = by_code.setdefault(code, set())
        pairs.add((city, state))
        pairs.update((city, alias) for alias in STATE_ALIASES.get(state, ()))
        if state[:2] == ("w", "p"):
            pairs.add((city, ("wp",) + state[2:]))
            pairs.add((city, ("wilayah", "persekutuan") + state[2:]))
    named_places = {place for pairs in by_code.values() for pair in pairs for place in pair if place}
    return by_code, named_places


def matches_postcode_places(parts, pairs):
    return any(parts in ((city,), (state,), (city + state,), (state + city,), (city, state), (state, city))
               for city, state in pairs)


def known_postcode_places(parts, places):
    if len(parts) == 1:
        words, = parts
        return words in places or any(words[:i] in places and words[i:] in places for i in range(1, len(words)))
    return bool(parts) and all(part in places for part in parts)
