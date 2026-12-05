"""Freeze the gate inventory, outline coverage and transferable lessons before paired runs."""

import argparse
import json
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from shapely.geometry import LineString, shape

from house_survey_blind_capture import load, persist, roads_at
from house_survey_google import survey_model
from house_survey_lessons import MOUNTS, OWNERSHIP, TECHNIQUES

SOURCE_RUN = "hs-6f460935ec45485dbbdad1e04dd60d2d"


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def freeze_guidance(database, run):
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute(
            """SELECT l.id, l.surface, l.recipe FROM survey_camera_reflections l
            WHERE l.run=? AND l.status='ready'
            ORDER BY (SELECT count(*) FROM survey_camera_lesson_uses u WHERE u.lesson=l.id
                      AND u.outcome IN ('confirmed','matched','corrected')) DESC, l.updated DESC, l.id""",
            (run,),
        )
        result = []
        for key, surface, encoded in rows:
            recipe = json.loads(encoded)
            mount, owner, technique = (recipe[field] for field in ("mount", "ownership", "technique"))
            result.append(
                {
                    "id": key,
                    "surface": surface,
                    "mount": mount,
                    "owner": owner,
                    "method": technique,
                    "cue": MOUNTS[mount] + "；" + OWNERSHIP[owner],
                    "technique": TECHNIQUES[technique],
                }
            )
    if not result:
        raise ValueError("No adjudicated source lessons")
    return result


def guidance(snapshot, stage):
    seen, tips = set(), []
    for lesson in sorted(snapshot, key=lambda row: row["surface"] != ("door" if stage == "door" else "gate")):
        signature = tuple(lesson[k] for k in ("mount", "method", "owner"))
        if signature not in seen:
            seen.add(signature)
            tips.append({k: lesson[k] for k in ("id", "surface", "method", "cue", "technique")})
        if len(tips) == 3:
            break
    return tips


def coverage(road, outlines, gates):
    links = {}
    for i, home in enumerate(outlines, 1):
        frontage = road.geo.local(LineString(home["frontage"]))
        endpoints = [
            road.project(road.geo.unproject(frontage.interpolate(f, normalized=True))) for f in (0, 1)
        ]
        lo, hi = sorted(s for s, offset in endpoints)
        side = "R" if sum(offset for _, offset in endpoints) >= 0 else "L"
        footprint = road.geo.local(shape(home["geometry"]))
        key = f"J{road.number}-roof-{i:03d}"
        links[key] = [
            g["id"]
            for g in gates
            if g["side"] == side
            and lo - 1.4 <= g["station"] <= hi + 1.4
            and footprint.distance(road.geo.local_point(g["point"])) < 12
        ]
    return links


def freeze(root, database, run, budget, model, *, camera_feedback=False, case_ids=None):
    decisions = load(root / "gate-audit.json")["decisions"]
    cases, diagnostic, inputs = [], {}, []
    for k, road in roads_at(root).items():
        branch = root / "reference" / k
        stamp = load(branch / "seal.json")
        if digest(branch / "sealed-truth.json") != stamp["sha256"]:
            raise ValueError("Broken reference seal")
        gates = [
            {field: entry[field] for field in ("id", "street", "side", "station", "point", "triangulated")}
            for entry in load(branch / "gates.json")
            if entry["id"] not in decisions
        ]
        outlines = root / "outlines" / f"J{k}.json"
        automatic = load(outlines)
        links = coverage(road, automatic["homes"], gates)
        for g in gates:
            station, offset = road.project(g["point"])
            g["offset"] = offset
            same_side = [
                other["station"] for other in gates if other["id"] != g["id"] and other["side"] == g["side"]
            ]
            start = max((s for s in same_side if s < station), default=station - 7)
            end = min((s for s in same_side if s >= station), default=station + 7)
            g["front"] = [
                road.position(station - min(3.5, (station - start) / 2), offset),
                road.position(station + min(3.5, (end - station) / 2), offset),
            ]
            g["outlines"] = [key for key, ids in links.items() if g["id"] in ids]
        diagnostic[k] = {
            "links": links,
            "gates": len(gates),
            "rawOutlines": len(links),
            "unresolvedTilePolygons": len(automatic["gaps"]),
            "gatesWithoutOutline": sum(not g["outlines"] for g in gates),
            "mergedOutlines": sum(len(link) > 1 for link in links.values()),
            "gatesWithMultipleOutlines": sum(len(g["outlines"]) > 1 for g in gates),
            "unmatchedOutlines": sum(not link for link in links.values()),
        }
        cases.extend(gates)
        inputs.extend(
            [
                outlines,
                root / "cameras" / k / "frames.json",
                root / "cameras" / k / "stops.json",
                branch / "seal.json",
            ]
        )
    if len(cases) != len({v["id"] for v in cases}):
        raise ValueError("Duplicate gate identity")
    if case_ids:
        selected = set(case_ids)
        cases = [case for case in cases if case["id"] in selected]
        if len(cases) != len(selected):
            raise ValueError("Selected trial contains an unknown gate")
    folder = root / "trial"
    contents = {"trial/cases.json": cases, "trial/lessons.json": freeze_guidance(database, run)}
    inputs += [root / "streets.json", root / "gate-audit.json"]
    hashes = {str(path.relative_to(root)): digest(path) for path in inputs}
    for name, data in contents.items():
        hashes[name] = sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    contract = {
        "version": 2,
        "cameraRules": "production-fov",
        "sourceRun": run,
        "model": model,
        "photoBudget": budget,
        "previewBudget": 2,
        "inputs": hashes,
    }
    if case_ids:
        contract["caseIds"] = sorted(case_ids)
    if camera_feedback:
        contract.update(cameraRules="camera-feedback-v1", modelRequestBudget=12, repairBudget=2)
    previous = folder / "contract.json"
    if previous.exists() and load(previous) != contract and (folder / "arms").exists():
        raise ValueError("A trial with a different contract already exists. Use a separate work directory.")
    for name, data in contents.items():
        persist(root / name, data)
    persist(folder / "coverage.json", diagnostic)
    freeze_pixels(root)
    persist(previous, contract)
    return contract


def freeze_pixels(root):
    images = [f["file"] for k in ("12", "13") for f in load(root / "cameras" / k / "frames.json")]
    hashes = {name: digest(root / name) for name in images}
    path = root / "trial" / "preview-sha256.json"
    if path.exists():
        if load(path) != hashes:
            raise ValueError("A frozen Google preview has changed")
        return hashes
    return persist(path, hashes)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("--database", type=Path, default=Path(".addresses/house-surveys-v2.sqlite3"))
    parser.add_argument("--source-run", default=SOURCE_RUN)
    parser.add_argument("--photos", type=int, default=4)
    parser.add_argument("--model", default=survey_model())
    parser.add_argument("--camera-feedback", action="store_true")
    parser.add_argument("--cases", nargs="+")
    args = parser.parse_args()
    if args.photos < 1:
        parser.error("--photos must be positive")
    freeze(args.work, args.database, args.source_run, args.photos, args.model,
           camera_feedback=args.camera_feedback, case_ids=args.cases)
