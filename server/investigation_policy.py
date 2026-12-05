"""Version a scan policy using reviewed streets and a separate, blind evaluation."""
import argparse
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from shapely.geometry import Point

from address_postcodes import tokens
from address_resolver import registry_path
from alamat_codes import registry
from entrance_review import survey_area

POLICY_TABLE = """
CREATE TABLE IF NOT EXISTS investigation_policy (
    id INTEGER PRIMARY KEY CHECK(id=1), strategy TEXT NOT NULL, evaluation TEXT NOT NULL
)
"""


def active_strategy(path):
    if not path.is_file():
        return "balanced"
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='investigation_policy'").fetchone():
            row = db.execute("SELECT strategy FROM investigation_policy WHERE id=1").fetchone()
            if row and row[0] == "neighbor_first":
                return row[0]
    return "balanced"


def passes_gate(baseline, challenger):
    return challenger["wrong"] == 0 and challenger["correct"] >= baseline["correct"] and (
        challenger["correct"] > baseline["correct"] or 0 < baseline["cost"]
        and challenger["cost"] <= .85 * baseline["cost"]
    )


def reviewed_streets(path):
    if not path.is_file():
        return set()
    with registry(path) as db:
        rows = db.execute("SELECT street, verification FROM addresses WHERE verification IS NOT NULL")
        coverage = db.execute("SELECT coverage FROM pilot WHERE id=1").fetchone()
        if not coverage:
            return set()
        postcode = json.loads(coverage[0])["postcode"]
        return {(postcode, tokens(street)) for street, value in rows if json.loads(value).get("recordedVia") == "map_review"}


def read_cases(path, training):
    cases = json.loads(path.read_text())
    streets = {(case["postcode"], tokens(case["street"])) for case in cases}
    addresses = {(case["postcode"], tokens(case["street"]), case["houseNumber"].upper()) for case in cases}
    if len(streets) < 3 or len(addresses) < 30 or len(addresses) != len(cases) or training & streets:
        raise ValueError("Use at least 30 distinct reviewed homes on three streets disjoint from training.")
    if any(case.get("reviewed") is not True for case in cases):
        raise ValueError("All evaluation entrances must be independently reviewed.")
    return cases


def evaluate(cases, strategy, costs):
    from investigation import investigate, point

    coverage, surveyed, roads, *_ = survey_area()
    names = {item["name"] for item in surveyed}
    score = {"correct": 0, "wrong": 0, "cost": 0., "agentRuns": 0}
    for case in cases:
        street, postcode = case["street"], case["postcode"]
        # The evaluator calls the same investigation and OCR tools, with no approved result cache.
        if street not in names or postcode != coverage["postcode"]:
            raise ValueError("The current local evaluation runner needs surveyed road and building geometry for every case.")
        point(case["entrance"])
        from shapely.geometry import MultiLineString
        path = MultiLineString([item["coordinates"] for item in roads if item["name"] == street])
        anchor = point(case["seed"])
        if path.distance(anchor) * 111_320 > 40:
            raise ValueError("Holdout seed must be near the street.")
        with TemporaryDirectory(prefix="alamat-holdout-") as directory:
            old = {key: os.environ.get(key) for key in ("ALAMAT_ADDRESS_DB", "ALAMAT_FACADE_INDEX")}
            os.environ.update(ALAMAT_ADDRESS_DB=str(Path(directory) / "empty-registry.sqlite3"),
                              ALAMAT_FACADE_INDEX=str(Path(directory) / "empty-photos.sqlite3"))
            try:
                run = {"dryRun": True, "cancelled": Event(), "strategy": strategy, "evaluate": True}
                result = investigate(street, postcode, coverage["locality"], case["houseNumber"], None, case["seed"], run)
            finally:
                for key, value in old.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
        usage = run.get("usage")
        if not usage or run.get("agentUnavailable") or result["status"] in {"scan_busy", "scan_incomplete", "no_coverage"}:
            raise ValueError("Evaluation requires a completed live Agent and imagery scan for every case.")
        score["agentRuns"] += 1
        score["cost"] += (usage["inputTokens"] * costs[0] + usage["outputTokens"] * costs[1]) / 1_000_000
        if result["status"] == "verified":
            correct = point(result["entrance"]).distance(Point(case["entrance"]["lng"], case["entrance"]["lat"])) * 111_320 <= 3
            score["correct" if correct else "wrong"] += 1
    score["cost"] /= len(cases)
    return score


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("holdout", type=Path)
    parser.add_argument("--input-usd-per-million", type=float, required=True)
    parser.add_argument("--output-usd-per-million", type=float, required=True)
    args = parser.parse_args()
    costs = args.input_usd_per_million, args.output_usd_per_million
    if min(costs) <= 0:
        parser.error("Enter positive model rates.")
    path = registry_path()
    training = reviewed_streets(path)
    if not training:
        parser.error("Add an independent, manually reviewed training street before evaluating.")
    cases = read_cases(args.holdout, training)
    baseline = evaluate(cases, "balanced", costs)
    challenger = evaluate(cases, "neighbor_first", costs)
    result = {"baseline": baseline, "challenger": challenger, "promoted": passes_gate(baseline, challenger)}
    if result["promoted"]:
        with registry(path, write=True) as db:
            db.execute(POLICY_TABLE)
            db.execute("INSERT OR REPLACE INTO investigation_policy VALUES (1, ?, ?)", ("neighbor_first", json.dumps(result)))
    print(json.dumps(result))


if __name__ == "__main__":
    main()
