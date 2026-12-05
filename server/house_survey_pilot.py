"""Score saved Google surveys against independently labelled homes and photos."""
import argparse
import json
from collections import Counter
from contextlib import closing
from pathlib import Path
from statistics import median

from shapely.geometry import shape

from house_survey_google import compare_literal
from house_survey_geometry import SurveyGeometry
from house_survey_store import SurveyStore, database_path


def overlap(a, b):
    return a.intersection(b).area / min(a.area, b.area)


def evaluate(samples, snapshot):
    counts = Counter()
    gains = [0, 0, 0]
    entrance_errors = {"gate": [], "door": []}
    reference_points = Counter()
    seen_runs, seen_homes, streets = set(), set(), set()
    truth_shapes = []
    for sample in samples:
        run = snapshot(sample["run"])
        street = sample["street"].strip().casefold()
        if not street or run["id"] in seen_runs or run["source"] != "google" or run["state"] != "completed":
            raise ValueError("每个样本须为一条街的独立、已完成的 Google 调查。")
        seen_runs.add(run["id"])
        streets.add(street)
        area = shape(run["selection"])
        geo = SurveyGeometry(area)
        truth = {}
        for home in sample["homes"]:
            key = home["id"]
            poly = shape(home["geometry"])
            if (not key or (street, key) in seen_homes or not isinstance(home["eligible"], bool)
                    or poly.geom_type != "Polygon" or not poly.is_valid or poly.area <= 0
                    or (home["plate"] is not None and not isinstance(home["plate"], str))
                    or not area.intersects(poly)):
                raise ValueError("人工户号、范围、首拍可见性或门牌标注无效。")
            if any(overlap(poly, other) >= .6 for other in truth_shapes):
                raise ValueError("独立样本中重复标注了同一片户框。")
            truth_shapes.append(poly)
            seen_homes.add((street, key))
            truth[key] = (poly, home)
            counts["eligible"] += home["eligible"]
            for surface in entrance_errors:
                if home[surface] is not None:
                    geo.local_point(home[surface])
                    reference_points[surface] += 1
        if not truth:
            raise ValueError("每个样本都需要人工独立标注的户框。")
        counts["homes"] += len(truth)
        matches, frequency = {}, Counter()
        for house in run["houses"]:
            poly = shape(house["geometry"])
            keys = [k for k, (p, _) in truth.items() if overlap(poly, p) >= .6]
            matches[house["id"]] = keys
            frequency.update(keys)
            counts["mergedOutlines"] += len(keys) > 1
            counts["extraOutlines"] += not keys
        counts["missedHomes"] += sum(frequency[k] == 0 for k in truth)
        counts["duplicateHomes"] += sum(frequency[k] > 1 for k in truth)

        def owner(shot, house_id, field):
            if not shot.get("sha256"):
                return None
            label = sample["frames"].get(house_id, {}).get(str(shot["attempt"]), {})
            if label.get("sha256") != shot["sha256"] or field not in label:
                raise ValueError(f"照片需独立复核或指纹已变化：{run['id']}/{house_id}/{shot['attempt']} ({field})")
            value = label[field]
            if value is not None and value not in truth:
                raise ValueError("照片归属应填写本选区的人工户号，无法确认时填写 null。")
            return value

        for house in run["houses"]:
            key = house["id"]
            candidates = matches[key]
            home = candidates[0] if len(candidates) == 1 and frequency[candidates[0]] == 1 else None
            if home is not None:
                for surface, errors in entrance_errors.items():
                    known = truth[home][1][surface]
                    estimate = (house.get("entrance") or {}).get(surface)
                    if known is not None and estimate is not None:
                        errors.append(geo.local_point(known).distance(geo.local_point(estimate)))
            shots = house["shots"]
            if not shots:
                raise ValueError("已完成的户缺少首拍记录。")
            first = owner(shots[0], key, "firstHouse")
            if home is not None and truth[home][1]["eligible"] and first == home:
                counts["firstHit"] += 1
            counts["thirdPhotos"] += len(shots) == 3 and bool(shots[2]["sha256"])
            result = house["result"]
            if result["plate"] is None:
                continue
            shot = shots[result["attempt"] - 1]
            plate_home = owner(shot, key, "plateHouse")
            if home is None or plate_home != home:
                counts["wrongHouse"] += 1
            elif compare_literal(truth[home][1]["plate"]) != compare_literal(result["plate"]):
                counts["wrongText"] += 1
            else:
                gains[shot["attempt"] - 1] += 1
    rate = counts["firstHit"] / counts["eligible"] if counts["eligible"] else 0
    enough = counts["homes"] >= 30 and len(streets) >= 3 and counts["eligible"] > 0
    accepted = enough and rate >= .90 and counts["wrongHouse"] == counts["wrongText"] == 0
    metrics = {k: counts[k] for k in ("homes", "eligible", "firstHit", "missedHomes", "duplicateHomes",
                                       "mergedOutlines", "extraOutlines", "wrongHouse", "wrongText", "thirdPhotos")}
    entrances = {surface: {"references": reference_points[surface], "compared": len(errors),
                           "missing": reference_points[surface] - len(errors),
                           "medianErrorMeters": round(median(errors), 2) if errors else None}
                 for surface, errors in entrance_errors.items()}
    return {**metrics, "streets": len(streets), "firstHitRate": rate, "correctByAttempt": gains, "entrances": entrances,
            "accepted": accepted, "recommendedLimit": (2 if gains[2] == 0 else 3) if accepted and counts["thirdPhotos"] else None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("labels", type=Path)
    parser.add_argument("--database", type=Path, default=database_path())
    parser.add_argument("--apply", action="store_true", help="Apply the qualified limit to future surveys")
    args = parser.parse_args()
    if not args.database.is_file():
        parser.error("调查库不存在。")
    store = SurveyStore(args.database)
    try:
        result = evaluate(json.loads(args.labels.read_text()), store.snapshot)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.apply:
            if not result["recommendedLimit"]:
                parser.error("样本或补拍证据不满足调整条件。")
            with closing(store.connect()) as db, db:
                db.execute("UPDATE survey_policy SET attempt_limit=? WHERE id=1", (result["recommendedLimit"],))
    except (KeyError, TypeError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
