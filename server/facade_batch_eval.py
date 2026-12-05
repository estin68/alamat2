"""Blind vision evaluation using two OpenAI Batch jobs and local entrance geometry."""
import argparse
import fcntl
import hashlib
import json
import sys
from collections import defaultdict
from contextlib import contextmanager
from itertools import combinations
from math import isfinite
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryFile

from PIL import Image, ImageOps
from openai import APIStatusError, OpenAI
from shapely.geometry import Point

from address_resolver import registry_path, valid_number
from facade_index import bearing, frame_metadata, match_readings, reject_colliding_locations, road_scope
from facade_transcription import (
    CROP_SCHEMA, MARK_SCHEMA, candidate_marks, crop_content, crop_for_mark, facade_tiles,
    localized_box, scan_content, single_mark, valid_text,
)
from investigation_policy import passes_gate, read_cases, reviewed_streets
from local_house_ocr import parse_street_plate

ENDPOINT = "/v1/responses"


def image_path(root, frame):
    path = (root / frame["file"]).resolve()
    if not path.is_relative_to(root) or path.stat().st_size > 60_000_000:
        raise ValueError("Use an original image inside the holdout directory, up to 60 MB.")
    return path


def load_photo(path):
    with Image.open(path) as photo:
        if photo.format not in ("JPEG", "PNG") or not 400 <= photo.width <= 8192 or not 300 <= photo.height <= 8192:
            raise ValueError("Use a JPEG or PNG original with supported dimensions.")
        return ImageOps.exif_transpose(photo).convert("RGB")


def load_holdout(path):
    cases = read_cases(path, reviewed_streets(registry_path()))
    fingerprint = hashlib.sha256(path.read_bytes())
    frames = {}
    used_digests = set()
    scopes = {}
    for case_index, case in enumerate(cases):
        street = case["street"]
        if street not in scopes:
            scopes[street] = road_scope(street)
        postcode, road, project, _, _ = scopes[street]
        if case["postcode"] != postcode or not valid_number(case["houseNumber"].lower()):
            raise ValueError("Every case must use a canonical address from the surveyed pilot.")
        point = Point(project(case["entrance"]["lng"], case["entrance"]["lat"]))
        if point.is_empty or not 2 <= road.distance(point) <= 20:
            raise ValueError("Use a manually reviewed entrance near its street.")
        if case["permission"] not in {"owned", "licensed"} or not case["source"].strip():
            raise ValueError("Each case needs image permission and attribution.")
        positions = []
        for frame_index, frame in enumerate(case["frames"]):
            metadata = frame_metadata(frame, road, project)
            if metadata["kind"] != "perspective":
                raise ValueError("The evaluation requires perspective originals with measured camera poses.")
            photo = image_path(path.parent.resolve(), frame)
            digest = hashlib.sha256(photo.read_bytes()).hexdigest()
            if digest in used_digests:
                raise ValueError("The holdout contains a duplicated original.")
            used_digests.add(digest)
            fingerprint.update(digest.encode())
            frames[f"{case_index}-{frame_index}"] = (case_index, photo, metadata, digest)
            positions.append(metadata["point"])
        if not any(a.distance(b) >= 3 for a, b in combinations(positions, 2)):
            raise ValueError("Each case needs at least two camera positions separated by three metres.")
    return cases, frames, scopes, fingerprint.hexdigest()


def line(key, model, name, schema, content, limit):
    return {"custom_id": key, "method": "POST", "url": ENDPOINT,
            "body": {"model": model, "store": False, "max_output_tokens": limit,
                     "text": {"format": {"type": "json_schema", "strict": True, "name": name, "schema": schema}},
                     "input": [{"role": "user", "content": content}]}}


def upload_requests(client, requests):
    with TemporaryFile("w+b") as upload_file:
        for request in requests:
            upload_file.write((json.dumps(request) + "\n").encode())
        if not upload_file.tell():
            return None
        upload_file.seek(0)
        return client.files.create(file=("alamat-eval.jsonl", upload_file), purpose="batch").id


def batch_output(client, identity, valid_ids):
    if identity is None:
        return {}, (0, 0)
    job = client.batches.retrieve(identity)
    if job.status != "completed":
        raise SystemExit(f"Batch {identity} is {job.status}.")
    results = {}
    input_tokens = output_tokens = 0
    rows = client.files.content(job.output_file_id).text.splitlines() if job.output_file_id else []
    for raw in rows:
        row = json.loads(raw)
        key = row["custom_id"]
        body = (row.get("response") or {}).get("body") or {}
        usage = body.get("usage") or {}
        input_tokens += usage.get("input_tokens", 0)
        output_tokens += usage.get("output_tokens", 0)
        if key not in valid_ids or key in results or body.get("status") != "completed":
            continue
        parts = [part for item in body["output"] if item["type"] == "message" for part in item["content"]]
        output = [part["text"] for part in parts if part["type"] == "output_text"]
        if len(output) == 1:
            results[key] = json.loads(output[0])
    if set(results) != set(valid_ids) or job.request_counts.failed:
        raise ValueError("Batch has missing or failed responses. Repeat the evaluation before comparing models.")
    return results, (input_tokens, output_tokens)


def score_cases(cases, frames, scopes, marks, reread):
    grouped = defaultdict(lambda: defaultdict(list))
    for key, reading in reread.items():
        mark = marks[key]
        if valid_text(reading["text"]) != mark["text"] or reading["surface"] == "other":
            continue
        case_index, photo_path, frame, digest = frames[key]
        try:
            number, coded = parse_street_plate(mark["text"], cases[case_index]["street"])
        except ValueError:
            continue
        box = localized_box(reading, mark["bounds"])
        if box is None:
            continue
        with load_photo(photo_path) as photo:
            left, top, right, bottom = box
            heading = bearing(photo, frame, (left + right) / 2, (top + bottom) / 2)
        grouped[case_index][number].append({"number": number, "heading": heading, "point": frame["point"],
                                           "digest": digest, "coded": coded, "physical": True})

    ground_truth = defaultdict(dict)
    for case in cases:
        _, _, project, _, _ = scopes[case["street"]]
        ground_truth[case["street"]][case["houseNumber"].upper()] = Point(
            project(case["entrance"]["lng"], case["entrance"]["lat"]),
        )
    read = correct = wrong = 0
    for case_index, case in enumerate(cases):
        postcode, road, project, coordinate, footprints = scopes[case["street"]]
        groups = grouped[case_index]
        number = case["houseNumber"].upper()
        read += number in groups
        entrances = {label: match_readings(items, road, footprints, coordinate, case["source"], case["street"])
                     for label, items in groups.items()}
        reject_colliding_locations(entrances, lambda p: Point(project(p["lng"], p["lat"])))
        reviewed = ground_truth[case["street"]]
        wrong_case = False
        for label, result in entrances.items():
            if result["status"] == "matched":
                door = result["entrance"]
                location = Point(project(door["lng"], door["lat"]))
                nearest = sorted((gate.distance(location), other) for other, gate in reviewed.items())
                distance, closest = nearest[0]
                unique = len(nearest) == 1 or nearest[1][0] - distance > .001
                aligned = unique and distance <= 3 and label == closest
                correct += label == number and aligned
                wrong_case |= not aligned and (distance <= 3 or label in reviewed)
        wrong += wrong_case
    return {"homes": len(cases), "read": read, "missedReads": len(cases) - read,
            "correct": correct, "wrong": wrong, "unmatchedHomes": len(cases) - correct}


@contextmanager
def batch_run_lock(path):
    with path.with_suffix(path.suffix + ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Another command is using this evaluation run.") from None
        yield


def save_run(path, state):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
        temp = Path(output.name)
        try:
            json.dump(state, output)
            output.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def submit_stage(client, path, run, stage, requests, *, retry_unconfirmed=False):
    input_key = stage + "Input"
    input_id = run.get(input_key)
    job = None
    if input_id:
        job = next((item for item in client.batches.list(limit=100) if item.input_file_id == input_id), None)
        if job is None and not retry_unconfirmed:
            raise SystemExit(f"No Batch job is visible yet for {input_id}. Retry recovery after checking the Batch dashboard.")
    else:
        input_id = upload_requests(client, requests)
        if input_id is None:
            save_run(path, {**run, stage: None})
            return
        run = {**run, input_key: input_id}
        save_run(path, run)
    if job is None:
        try:
            job = client.batches.create(input_file_id=input_id, endpoint=ENDPOINT, completion_window="24h")
        except APIStatusError as error:
            if error.status_code in {400, 401, 403, 404, 422, 429}:
                save_run(path, {key: value for key, value in run.items() if key != input_key})
            raise
    try:
        save_run(path, {**run, stage: job.id})
    except OSError:
        print(f"Batch {job.id} was accepted. Re-run the same stage to recover it from input file {input_id}.",
              file=sys.stderr)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("preflight", "start", "crop", "report", "compare"))
    parser.add_argument("dataset", type=Path)
    parser.add_argument("run", type=Path, nargs="?")
    parser.add_argument("--model", default="gpt-5.4")
    parser.add_argument("--input-usd-per-million", type=float)
    parser.add_argument("--output-usd-per-million", type=float)
    parser.add_argument("--retry-unconfirmed", action="store_true",
                        help="Resubmit an interrupted stage after confirming no job exists for its input file.")
    args = parser.parse_args()

    if args.stage == "compare":
        if args.run is None:
            parser.error("Provide the baseline and challenger reports.")
        baseline = json.loads(args.dataset.read_text())
        challenger = json.loads(args.run.read_text())
        if baseline["holdout"] != challenger["holdout"]:
            raise ValueError("Compare reports from the same frozen holdout.")
        print(json.dumps({"recommend": passes_gate(baseline, challenger), "baseline": baseline, "challenger": challenger}))
        return
    cases, frames, scopes, fingerprint = load_holdout(args.dataset)
    if args.stage == "preflight":
        for _, path, _, _ in frames.values():
            load_photo(path).close()
        print(json.dumps({"homes": len(cases), "frames": len(frames), "streets": len(scopes), "holdout": fingerprint}))
        return
    if args.run is None:
        parser.error("Provide a run metadata file.")
    if args.stage == "report":
        rates = (args.input_usd_per_million, args.output_usd_per_million)
        if any(rate is None or not isfinite(rate) or rate <= 0 for rate in rates):
            parser.error("Provide positive per-million Batch rates for both input and output.")
    args.run = args.run.resolve()
    with batch_run_lock(args.run), OpenAI(timeout=120, max_retries=0) as client:
        if args.stage == "start":
            run = (json.loads(args.run.read_text()) if args.run.exists()
                   else {"holdout": fingerprint, "model": args.model})
            if run["holdout"] != fingerprint or run["model"] != args.model or "scan" in run:
                raise ValueError("This path already has an evaluation run for another job.")
            requests = (line(key, args.model, "facade_mark_scan", MARK_SCHEMA,
                             scan_content(facade_tiles(load_photo(path)), args.model), 2300)
                        for key, (_, path, _, _) in frames.items())
            submit_stage(client, args.run, run, "scan", requests, retry_unconfirmed=args.retry_unconfirmed)
            return

        run = json.loads(args.run.read_text())
        if run["holdout"] != fingerprint:
            raise ValueError("The holdout or its images changed since the first Batch job.")
        model = run["model"]
        if args.stage == "crop":
            if "crop" in run:
                raise ValueError("A crop batch has already been submitted for this run.")
            if "cropInput" in run:
                submit_stage(client, args.run, run, "crop", (), retry_unconfirmed=args.retry_unconfirmed)
                return
            if "scan" not in run:
                raise SystemExit("Recover the scan job with the start command before preparing crops.")
            results, tokens = batch_output(client, run["scan"], frames)
            marks = {}
            for key, result in results.items():
                with load_photo(frames[key][1]) as photo:
                    mark = single_mark(candidate_marks(result["marks"], facade_tiles(photo)))
                    if mark is not None:
                        crop, bounds = crop_for_mark(photo, mark["box"])
                        crop.close()
                        marks[key] = {"text": mark["text"], "box": mark["box"], "bounds": bounds}
            requests = (line(key, model, "facade_mark_crop", CROP_SCHEMA,
                             crop_content(crop_for_mark(load_photo(frames[key][1]), mark["box"])[0], model), 180)
                        for key, mark in marks.items())
            run.update(marks=marks, scanTokens=tokens)
            submit_stage(client, args.run, run, "crop", requests)
            return

        if "crop" not in run:
            raise SystemExit("Complete the crop stage before requesting a report.")
        results, crop_tokens = batch_output(client, run["crop"], run["marks"])
        score = score_cases(cases, frames, scopes, run["marks"], results)
        cost = sum((scan + crop) * rate for scan, crop, rate in zip(run["scanTokens"], crop_tokens, rates, strict=True)) / 1_000_000
        print(json.dumps({**score, "model": model, "holdout": fingerprint, "totalCost": cost, "cost": cost / len(cases)}))


if __name__ == "__main__":
    main()
