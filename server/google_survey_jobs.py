"""Background Google Street View investigations for the local Temiang pilot."""
import json
import hashlib
import logging
import math
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from functools import lru_cache
from pathlib import Path
from threading import Event, Lock, Thread
from time import time

from shapely import transform, union_all
from shapely.geometry import LineString, MultiLineString, Point, mapping, shape
from shapely.ops import nearest_points

from facade_index import jpeg_image
from google_survey_capture import (StreetClient, SurveyPause, SurveyRoad, evidence_preview,
                                   center, google_key, google_ready, image_ray, pose_id,
                                   remember_evidence_preview, shifted)
from google_selection_scan import frontage_angle_band, point_on_row, recover_selection_reads, scan_selection
from google_selection_reader import focused_ocr, observed_literal, ocr_plates, plate_number, plate_text, retake_plaque_ocr, vision_reading
from frontage_row_scan import FULL, remaining_refocus, scan_row
from google_survey_report import (as_result, frontage_counts, is_registered_photo_pin, make_report, measured_gates, records_for, registered_row,
                                  refresh_reviewed_pins, restore_conflicts, store_pairs)
from google_survey_scan import gather_observations, join_adjacent_reads, partial_parts, scan_segment, segment_report
from street_survey import azimuth, catalog, identify, inventory, pilot_segment, summary, survey_conflict
from survey_ledger import Ledger, SurveyHeld, encode, ledger_path
from house_number_vision import VisionError, count_vision_dispatches
from alamat_codes import ClaimConflict
from entrance_review import EntranceEvidenceError, survey_street_names
from map_address_registry import list_map_addresses, revoke_photo_review_entrance, save_map_entrance, street_registry_evidence
from address_resolver import registry_path
from street_frontage import StreetFrontages, house_rows, photo_identity, saved_rows, scope
from address_photo_evidence import uploaded_plate_views
from street_review import review_batch_links

LOG = logging.getLogger(__name__)
PILOTS = ("Jalan Desa Temiang 1","Jalan Desa Temiang 3")
WORKERS = {}
LOCK = Lock()
PHOTO_AUDIT = Lock()


@lru_cache(maxsize=45)
def road_for(street):
    return SurveyRoad(street)


def street_spec(payload):
    street, strategy, cold, signature = identify(payload)
    parts = json.loads(signature)
    return {"kind":"street","street":street,"strategy":strategy,"cold":cold,**({"span":parts[4]} if len(parts)>4 else {})}


def pilots():
    roads = inventory()[0]
    return {street:pilot_segment([f["geometry"]["coordinates"] for f in roads[street]]) for street in PILOTS}


@lru_cache(maxsize=4)
def service(path, namespace):
    return Ledger(path,namespace)


def ledger():
    return service(str(ledger_path().resolve()),str(registry_path().resolve()))


def matching_selections(db, store, spec, through=None):
    """An alias or reader upgrade must not split the history of the same drawn area."""
    return db.execute("""SELECT id,state,spec FROM jobs WHERE namespace=? AND
        json_extract(spec,'$.kind')='selection' AND json_extract(spec,'$.street')=? AND
        json_extract(spec,'$.polygon')=? AND json_extract(spec,'$.number') IS ?
        AND coalesce(json_extract(spec,'$.cold'),0)=? AND coalesce(json_extract(spec,'$.doorFirst'),0)=?
        AND (? IS NULL OR rowid <= (SELECT rowid FROM jobs WHERE id=?))
        ORDER BY rowid DESC""", (store.namespace, spec['street'], encode(spec['polygon']),
            spec.get('number'), bool(spec.get('cold')), bool(spec.get('doorFirst')), through, through))


def open_selection(spec, retry_from=None, continue_saved=False):
    """Opening a polygon reuses local results before requesting new imagery."""
    if retry_from or continue_saved:
        return begin(spec, retry_from=retry_from)
    store = ledger()
    with closing(store.connect()) as db:
        existing = matching_selections(db, store, spec).fetchone()
        prior_survey = db.execute("""SELECT 1 FROM jobs j WHERE namespace=? AND json_extract(spec,'$.street')=?
            AND coalesce(json_extract(spec,'$.cold'),0)=0 AND EXISTS (SELECT 1 FROM segments WHERE job=j.id)
            LIMIT 1""", (store.namespace, spec["street"])).fetchone()
    if existing:
        if existing["state"] in ("complete", "paused"):
            return snapshot(store, existing["id"])
        return begin(spec)
    if spec.get("cold"):
        return begin(spec)
    area = shape(spec["polygon"])
    evidence = street_registry_evidence(Path(store.namespace), spec["street"], area)
    if spec.get("number"):
        evidence = {key: [r for r in entries if r["houseNumber"] == spec["number"]] for key, entries in evidence.items()}
    saved_households = {}
    if prior_survey and not any(evidence.values()):
        from survey_households import has_survey_record, household_report
        report = household_report(store, road_for(spec["street"]), area)
        number = spec.get("number")
        unlocated = [r for r in report.get("unlocatedReadings", []) if not number or r["number"] == number]
        def relevant(slot):
            if number:
                return (slot.get("number") == number or number in slot.get("reviewedNumbers", [])
                        or any(clue["number"] == number for clue in slot.get("plateLeads", [])))
            return has_survey_record(slot) or slot.get("plateLeads")
        counted = [s for s in report["households"] if s.get("countBasis")]
        already_covered = bool(counted) and all(has_survey_record(s) for s in counted) and not report["counts"].get("gap")
        if already_covered or unlocated or any(relevant(s) for s in report["households"]):
            saved_households = {"householdCounts": report["counts"], "householdRevision": report["revision"],
                                "unlocatedReadings": unlocated}
    if saved_households or evidence["reviewedPlates"] or evidence["registeredEntrances"]:
        entrances = [{"addressId": r["id"], "street": r["street"], "number": r["houseNumber"],
                      "source": "verified", "point": [r["entrance"]["lng"], r["entrance"]["lat"]],
                      **{k: r[k] for k in ("footprint", "viewpoint", "approachStreet") if r.get(k)}}
                     for r in evidence["registeredEntrances"]]
        return {"status": "stored_selection", "sourceEngine": "household_inventory" if saved_households else "registry", "entrances": entrances,
                "reviewedPlates": evidence["reviewedPlates"], "scanned": 0, **saved_households}
    return begin(spec)


def selection_job(store, spec, retry_from):
    original = store.identity(spec)
    with store.write() as db:
        latest = matching_selections(db, store, spec).fetchone()
        if not latest:
            if retry_from is not None:
                raise ValueError("选区调查已变更，请重新画框。")
            return store.create_in(db, {**spec, "selectionKey": original}), False
        job = latest["id"]
        if job != retry_from or store.is_held(db):
            return job, False
        previous = json.loads(latest["spec"])
        if latest["state"] == "complete" or (latest["state"] == "paused" and (
                job == original or previous.get("doorRevision", 0) < spec.get("doorRevision", 0))):
            # Keep past evidence and request counts. Repeated clicks on that result share one new job.
            return store.create_in(db, {**spec, "selectionKey": previous.get("selectionKey", job), "retryFrom": job}), False
        return job, latest["state"] == "paused"


def begin(spec, *, retry_from=None):
    store = ledger()
    drawn = spec["kind"] == "selection" and spec.get("polygon") is not None
    job, resume = selection_job(store, spec, retry_from) if drawn else (store.submit(spec), False)
    if resume:
        try:
            store.control(job, resume=True)
        except SurveyHeld:
            return {**snapshot(store, job), "reason": "global_hold"}
    row = store.get(job)
    if row["state"] == "complete" and spec.get("range", {}).get("scanScope"):
        resume_unfinished_photos(store, job)
    if row["state"] == "paused" and retry_from is None:
        reason = row["reason"] or ""
        if reason.endswith("_budget") or (
            reason in ("missing_configuration", "google_unavailable", "google_quota", "google_denied") and google_ready()
        ):
            store.control(job, resume=True, automatic=True)
    ensure_worker(store)
    return snapshot(store, job)


def resume_unfinished_photos(store, job):
    # A completed search can have old optical evidence from before targeted re-framing.
    # Keep the same request ledger. A second tab must never enqueue (or pay for) the shot twice.
    with store.write() as db:
        if store.is_held(db):
            return
        saved = db.execute("""SELECT result FROM jobs WHERE id=? AND namespace=? AND state='complete'
                           AND id NOT IN (SELECT job FROM survey_hidden_progress)""",
                           (job, store.namespace)).fetchone()
        if not saved or not saved["result"]:
            return
        pending = {h["candidateId"] for h in json.loads(saved["result"])["houses"] if h["status"] in ("read", "pending")}
        if not pending:
            return
        rows = db.execute("SELECT seq,work,result FROM segments WHERE job=? AND result IS NOT NULL", (job,)).fetchall()
        for row in rows:
            work = json.loads(row["work"])
            if remaining_refocus(work, json.loads(row["result"]), pending):
                db.execute("UPDATE segments SET work=?,result=NULL WHERE job=? AND seq=?",
                           (encode(work), job, row["seq"]))
                db.execute("UPDATE jobs SET state='queued',result=NULL,reason=NULL,updated=? WHERE id=?",
                           (time(), job))


def begin_frontage(payload):
    from map_range import map_range
    result = map_range({"address": payload.get("address"), "frontage": "investigate"})
    if not result.get("rangeRevision") or result["rangeRevision"] != payload.get("rangeRevision"):
        raise ValueError("画框范围已变化，请重新搜索街道。")
    return begin({**scope(result), "range": result, "doorFirst": True, "doorRevision": 14})


def set_frontage_evidence_id(house):
    house.pop("evidenceId", None)
    if house.get("evidence") or house.get("reading") or house.get("savedPhoto") or house.get("attempts"):
        refs = [house.get(k) for k in ("candidateId", "literal", "evidence", "observations", "reading", "readingGate", "savedPhoto", "addressId")]
        if house.get("attempts"):
            refs.append(house["attempts"])
        if house.get("addressId"):
            refs.extend((house.get("point"), house.get("viewpoint")))
        house["evidenceId"] = hashlib.sha256(encode(refs).encode()).hexdigest()[:24]


def frontage_result(store, job, spec, *, persist=False):
    route = road_for(spec["street"])
    path = Path(store.namespace)
    tasks = store.tasks(job)
    houses, unassigned, raw_clues = house_rows(spec, saved_rows(path, spec), partial_parts(route, tasks))
    if spec["range"].get("scanScope"):
        by_id = {house["candidateId"]: house for house in houses}
        for task in tasks:
            work = json.loads(task["work"])
            for shot in sorted(work.get("shots", {}).values(), key=lambda s: (
                    s.get("order", 0), s["mode"].startswith("confirm"), s["mode"].endswith("_detail"))):
                house = by_id.get(shot.get("targetId"))
                if house is None:
                    continue
                reading = shot["read"]
                house.setdefault("attempts", []).append({
                    "role": shot["mode"], "reason": shot.get("reason"), "pose": shot["pose"],
                    "digest": reading.get("digest"), "plaque": reading.get("plaque"),
                    "literal": next((m["literal"] for m in reading["marks"]), None),
                    "state": reading["state"], "rejection": reading.get("rejection"),
                    "cropReread": bool(reading.get("cropReread")),
                })
    clues = [{**raw_clues[number], "candidateId": f"observation/{number}"} for number in unassigned if number in raw_clues]
    # A verified entrance can be stored with its proof while the independent building boundary awaits review.
    all_rows = houses + clues
    if persist:
        footprints = {f["properties"]["candidateId"]: f["geometry"] for f in spec["range"]["geometry"]["features"]
                      if f["properties"].get("candidateId")}
        store_pairs(path, job, route, all_rows, False, footprints=footprints)
    for house in all_rows:
        set_frontage_evidence_id(house)
    return {"rangeRevision": spec["revision"], "jobId": job, "houses": houses, "clues": clues, "unassigned": unassigned}


def refresh_frontage_pins(store, job, spec, result):
    """Project archived houses onto current registry proofs without writing back to the old survey."""
    houses, clues = result.get("houses", []), result.get("clues", [])
    pinned = []
    for row in houses + clues:
        if row.get("addressId") and (row.get("status") in ("verified", "reused") or survey_conflict(row)):
            pinned.append(row)
        elif survey_conflict(row):
            row["status"] = "conflict"
    if not pinned:
        return
    path = Path(store.namespace)
    current = {r["id"]: r for r in list_map_addresses({}, path)["records"] if r.get("surveyStreet", r["street"]) == spec["street"]}
    uploaded = saved_rows(path, spec) if any(row.get("savedPhoto") for row in pinned) else {}
    unassigned = set(result.get("unassigned", []))
    frontages = None
    for row in pinned:
        key, number = row["candidateId"], row["number"]
        disputed = survey_conflict(row)
        live = None if disputed else current.get(row["addressId"])
        if live and live["entrance"] != row.get("point"):
            if frontages is None:
                try:
                    frontages = StreetFrontages(road_for(spec["street"]), spec, {})
                except KeyError:
                    frontages = False
            if not frontages or frontages.owner(frontages.route.point({"point": live["entrance"]})) != key:
                live = None
        proof = (live or {}).get("surveyProof") or {}
        active = uploaded.get("saved/" + row["addressId"], {})
        literal = proof.get("literal") or active.get("literal") or (live or {}).get("houseNumber")
        evidence = proof.get("evidence") or []
        same = live and (not row.get("surveyProof") or row["surveyProof"] == proof) and (
            row.get("point"), number, row.get("literal"), row.get("evidence") or [], row.get("savedPhoto")) == (
            live["entrance"], live["houseNumber"], literal, evidence, active.get("savedPhoto"))
        current_view = (live or {}).get("viewpoint") or active.get("viewpoint")
        if same:
            if current_view != row.get("viewpoint"):
                row.pop("viewpoint", None)
                if current_view:
                    row["viewpoint"] = current_view
                set_frontage_evidence_id(row)
            continue
        # The run can still have seen a literal even after that house's ownership was withdrawn.
        frames = [row["reading"]] if row.get("reading") else []
        if row["status"] == "verified" or row.get("readThisRun"):
            frames.extend(group["plate"] for group in row.get("evidence", [])
                          if group.get("plate") and group.get("literal", row["literal"]) == row["literal"])
        if row in clues:
            unassigned.discard(number)
        reading = None
        if not live or live["houseNumber"] != number:
            reading = next((frame for frame in frames if archived_frame_current(store, job, frame)), None)
        if reading:
            clue_key = "observation/" + number
            if not any(clue is not row and clue["candidateId"] == clue_key for clue in clues):
                clue = {"candidateId": clue_key, "number": number, "literal": row["literal"], "reading": reading,
                        "status": "read", "reason": "needs_views"}
                set_frontage_evidence_id(clue)
                clues.append(clue)
                unassigned.add(number)
        attempts, reason = row.get("attempts"), row.get("reason")
        row.clear()
        row.update(candidateId=key, status="conflict" if disputed else "pending")
        if disputed:
            row["reason"] = reason or "conflicting_readings"
        if attempts:
            row["attempts"] = attempts
        if live:
            row.update(status="reused", number=live["houseNumber"], literal=literal, point=live["entrance"],
                       addressId=live["id"], evidence=evidence, hasEvidence=bool(evidence or active.get("savedPhoto")))
            if proof:
                row["surveyProof"] = proof
            if current_view:
                row["viewpoint"] = current_view
            if active.get("savedPhoto"):
                row["savedPhoto"] = active["savedPhoto"]
        set_frontage_evidence_id(row)
    result["clues"] = [row for row in clues if row.get("number") or row.get("attempts")]
    result["unassigned"] = sorted(unassigned)


def selection_photo_reviews(store, job, spec):
    with closing(store.connect()) as db:
        if spec.get("polygon"):
            rows = matching_selections(db, store, spec, through=job)
        else:
            selection = spec.get("selectionKey") or job
            rows = db.execute("""SELECT id FROM jobs WHERE namespace=? AND (id=? OR json_extract(spec,'$.selectionKey')=?)
                AND rowid <= (SELECT rowid FROM jobs WHERE id=?) ORDER BY rowid DESC""",
                (store.namespace, selection, selection, job))
        batches = [row["id"] for row in rows]
    return review_batch_links(Path(store.namespace), batches)


def photo_literals(marks):
    return list(dict.fromkeys(value for mark in marks if isinstance(value := observed_literal(mark), str)))


def photo_mark_boxes(read, literal):
    return {tuple(mark["box"]) for group in ("marks", "visualCandidates", "unlocatedMarks")
            for mark in read.get(group, []) if observed_literal(mark) == literal and mark.get("box")}


def captured_photo_id(job, key, digest):
    return hashlib.sha256(encode([job, key, digest]).encode()).hexdigest()[:20]


def photo_candidates(read):
    projected_outside = read.get("unlocatedMarks", [])
    marks = [*read.get("visualCandidates", []), *projected_outside]
    candidates = photo_literals(marks)
    unlocated = photo_literals(projected_outside)
    source = "ocr" if any(n not in unlocated for n in candidates) else read.get("reader")
    return {"candidateReadings": candidates, "candidateSource": source if candidates else None,
            "unlocatedReadings": unlocated}


def photo_review_href(job, photo):
    port = int(os.environ.get("ALAMAT_ADDRESS_PORT", "8101"))
    return f"http://127.0.0.1:{port}/alamat/survey-photo/{job}/{photo}.html"


def captured_photos(store, job, *, records=None):
    """List checkpointed camera poses without retaining Google image bytes."""
    photos, references = [], {}
    feedback = store.photo_feedback(job)
    spec = json.loads(store.get(job)["spec"])
    paired_views = spec.get("doorRevision", 0) >= 14
    for task in store.tasks(job):
        shots = json.loads(task["work"] or "{}").get("shots", {})
        entries = shots.items()
        if paired_views:
            roles = {"wide": 0, "wide_retry": 1, "detail": 2}
            sources = {"first": 0, "wide_retry": 1, "alternate": 2}
            def source(shot):
                return shot.get("sourceMode") or ("first" if shot.get("mode") == "detail" else shot.get("mode"))
            wide_poses = {}
            for shot in shots.values():
                if shot.get("viewRole") in ("wide", "wide_retry") and isinstance(shot.get("pose"), dict):
                    wide_poses.setdefault((shot.get("id"), source(shot)), pose_id(shot["pose"]))
            def pair_pose(shot):
                if shot.get("viewRole") in ("wide", "wide_retry") and isinstance(shot.get("pose"), dict):
                    return pose_id(shot["pose"])
                first_pose = (shot.get("read") or {}).get("firstPose") if shot.get("viewRole") == "detail" else None
                if isinstance(first_pose, dict):
                    return pose_id(first_pose)
                return wide_poses.get((shot.get("id"), source(shot)), "")
            entries = sorted(entries, key=lambda item: (
                item[1].get("id", 10**6),
                sources.get(source(item[1]), 3), pair_pose(item[1]),
                roles.get(item[1].get("viewRole"), 3), item[0]))
        for key, shot in entries:
            read = shot.get("read") or {}
            pose, digest = shot.get("pose"), read.get("digest")
            if not isinstance(pose, dict) or not isinstance(digest, str) or not digest:
                continue
            photo_id = captured_photo_id(job, key, digest)
            if photo_id in references:
                continue
            photo = {"id": photo_id, "index": len(photos) + 1, "heading": pose.get("heading"),
                     "pitch": pose.get("pitch"), "fov": pose.get("fov"), "mode": shot.get("mode"),
                     "viewRole": shot.get("viewRole"), "doorVisible": shot.get("doorVisible"),
                     "readings": photo_literals(read.get("marks", [])), **photo_candidates(read),
                     "readingSource": read.get("reader"),
                     "capturedAt": pose.get("date"),
                     "feedback": feedback.get(photo_id, {"revision": None, "action": "pending",
                                                        "literal": None, "note": "", "camera": None,
                                                        "reviewedAt": None}),
                     "href": photo_review_href(job, photo_id)}
            photos.append(photo)
            references[photo_id] = {"pose": pose, "digest": digest, "bounds": FULL, "read": read, "slotId": shot.get("slotId"),
                                    "candidateId": shot.get("candidateId"), "aim": shot.get("aim")}
    last_index = len(photos)
    for retake in store.photo_retakes(job):
        photo_id, pose, digest, read = (retake[key] for key in ("id", "pose", "digest", "read"))
        if photo_id in references:
            continue
        role = read.get("surveyRole") or ("step" if read.get("state") == "step_preview" else "retake")
        parent = next((photo for photo in photos if photo["id"] == retake["parentPhoto"]), None)
        if role != "review":
            last_index += 1
        photos.append({"id": photo_id, "index": parent["index"] if role == "review" and parent else last_index,
                       "heading": pose["heading"],
                       "pitch": pose["pitch"], "fov": pose["fov"], "mode": role, "viewRole": role,
                       "doorVisible": (None if role == "step" or read.get("state") == "vision_failed" else
                                       bool(read.get("door") or read.get("visibleDoor"))),
                       **({"visionStatus": "failed"} if read.get("state") == "vision_failed" else {}),
                       "readings": photo_literals(read.get("marks", [])), **photo_candidates(read),
                       "readingSource": read.get("reader"),
                       "capturedAt": pose.get("date"), "parentPhoto": retake["parentPhoto"],
                       "parentIndex": parent["index"] if parent else None,
                       "feedback": feedback.get(photo_id, {"revision": None, "action": "pending",
                                                          "literal": None, "note": "", "camera": None,
                                                          "reviewedAt": None}),
                       "href": photo_review_href(job, photo_id)})
        if role == "review" and parent:
            parent["reviewPhoto"] = photos[-1]
            if photos[-1]["feedback"]["action"] != "pending":
                parent["reviewFeedbackPhoto"] = photos[-1]
        references[photo_id] = {"pose": pose, "digest": digest, "bounds": FULL, "read": read}
    registered = {}
    for record in records if records is not None else list_map_addresses({}, Path(store.namespace))["records"]:
        proof = record.get("surveyProof") or {}
        if proof.get("jobId") == job and proof.get("method") == "operator_photo_feedback":
            registered[proof.get("photoId")] = record["id"]
        for support in record.get("operatorPhotoSupports", []):
            if support["jobId"] == job:
                registered[support["photoId"]] = record["id"]
    for photo in photos:
        photo["evidenceStatus"] = "inferred_only" if photo["feedback"]["action"] == "streetview_missing" else None
        photo["registeredAddressId"] = registered.get(photo["id"])
    return photos, references


def batch_photos(store, job):
    """Flag identical archived pixels when measuring the yield of newly seen images."""
    photos, refs = captured_photos(store, job)
    photos = [p for p in photos if p["viewRole"] != "review"]
    if not photos:
        return photos
    with closing(store.connect()) as db:
        prior_digests = db.execute("""
            WITH prior AS (SELECT id FROM jobs WHERE namespace=?
                AND rowid < (SELECT rowid FROM jobs WHERE id=?))
            SELECT json_extract(shot.value, '$.read.digest') FROM prior
            JOIN segments ON segments.job=prior.id, json_each(segments.work, '$.shots') AS shot
            UNION ALL
            SELECT digest FROM prior JOIN survey_photo_retakes ON survey_photo_retakes.job=prior.id
            WHERE json_extract(survey_photo_retakes.reading, '$.surveyRole') IS NOT 'review'
        """, (store.namespace, job))
        seen = {row[0] for row in prior_digests if row[0]}
    for photo in photos:
        digest = refs[photo["id"]]["digest"]
        photo["repeatedImage"] = digest in seen
        seen.add(digest)
    return photos


def selection_street_label(street, requested=None):
    names = survey_street_names(street)
    if requested and requested != street:
        return requested
    return names[1] if len(names) > 1 else street


def independent_photo_evidence_current(path, proof):
    """A review of the selected street's entrance follows that exact frame across its duplicate URLs."""
    from survey_plate_context import REJECTED_ACTIONS

    def pixels(frame):
        pose = frame.get("pose") or {}
        point = pose.get("point") or {}
        if frame.get("digest") and all(k in pose for k in ("pano", "heading", "pitch", "fov")):
            return (frame["digest"], pose_id(pose), point.get("lng"), point.get("lat"))

    frames = {pixels(group[key]) for group in proof["evidence"] if isinstance(group, dict)
              for key in ("plate", "gate", "innerDoor") if isinstance(group.get(key), dict)}
    frames.discard(None)
    if not frames:
        return True
    with survey_evidence_db() as db:
        if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE name='survey_photo_feedback'").fetchone():
            return True
        namespace = str(path.resolve())
        flags = ",".join("?" for _ in REJECTED_ACTIONS)
        reviews = db.execute(f"""SELECT f.job, f.photo FROM survey_photo_feedback f JOIN jobs j ON j.id=f.job
            WHERE j.namespace=? AND coalesce(json_extract(j.spec,'$.cold'),0)=0
              AND json_extract(j.spec,'$.street')=(SELECT json_extract(spec,'$.street') FROM jobs WHERE id=? AND namespace=?)
              AND f.action IN ({flags}) AND f.revision=(SELECT max(r.revision) FROM survey_photo_feedback r
                  WHERE r.job=f.job AND r.photo=f.photo) ORDER BY f.job""",
            (namespace, proof.get("jobId"), namespace, *REJECTED_ACTIONS))
        last_job, shots = None, []
        for job, photo in reviews:
            if job != last_job:
                last_job, shots = job, checkpoint_photos(db, job)
            frame = fixed_photo_reference(db, job, photo, shots)
            if frame and pixels(frame) in frames:
                return False
    return True


def selection_photos(area):
    """Find recent photographed runs that substantially overlap the visible selection."""
    store = ledger()
    with closing(store.connect()) as db:
        rows = db.execute("""SELECT id, spec, state, updated FROM jobs WHERE namespace=?
            AND json_extract(spec,'$.kind')='selection' AND coalesce(json_extract(spec,'$.cold'),0)=0
            ORDER BY updated DESC, rowid DESC""",
                          (store.namespace,)).fetchall()
    runs = []
    for row in rows:
        spec = json.loads(row["spec"])
        if not spec.get("polygon"):
            continue
        polygon = shape(spec["polygon"])
        if not polygon.is_valid or polygon.is_empty or not polygon.intersects(area):
            continue
        if polygon.intersection(area).area / min(polygon.area, area.area) < .35:
            continue
        photos = batch_photos(store, row["id"])
        if photos:
            port = int(os.environ.get("ALAMAT_ADDRESS_PORT", "8101"))
            first = max(1, len(photos) - 15)
            if first > 1 and photos[first - 1]["viewRole"] == "detail" and photos[first - 2]["viewRole"] in ("wide", "wide_retry"):
                first -= 1
            review_count = max(16, min(20, len(photos) - first + 1))
            runs.append({"jobId": row["id"], "street": spec["street"],
                         "streetLabel": selection_street_label(spec["street"], spec.get("streetLabel")), "state": row["state"],
                         "updated": row["updated"], "photos": photos,
                         "batchCount": min(len(photos), review_count),
                         "batchHref": f"http://127.0.0.1:{port}/alamat/survey-photo-batch/{row['id']}.html?from={first}&count={review_count}"})
        if len(runs) == 3:
            break
    return {"status": "ready", "runs": runs}


def selection_photo(payload):
    store, job, photo_id, photos, references = selection_photo_reference(payload)
    ref = references.get(photo_id)
    if not ref:
        return {"status": "unavailable"}
    photo = next(photo for photo in photos if photo["id"] == photo_id)
    spec = json.loads(store.get(job)["spec"])
    if street := spec.get("street"):
        photo.update(street=street, streetLabel=selection_street_label(street, spec.get("streetLabel")))
    if spec.get("kind") == "selection":
        first = 1 + (photo["index"] - 1) // 16 * 16
        photo["batchHref"] = f"/alamat/survey-photo-batch/{job}.html?from={first}&count=16"
    if not google_key():
        return {"status": "unavailable", "photo": photo}
    client = StreetClient(lambda kind: store.reserve_manual_preview(job, kind))
    try:
        image = evidence_preview(client, ref)
    except SurveyPause as error:
        return {"status": "paused", "reason": str(error), "photo": photo}
    if not image:
        # The capture digest protects the original OCR evidence. A changed
        # Google frame is still useful for camera feedback when labelled as new.
        try:
            frame = client.image(ref["pose"])
        except SurveyPause as error:
            return {"status": "paused", "reason": str(error), "photo": photo}
        if not frame:
            return {"status": "imagery_changed", "photo": photo}
        return {"status": "view_changed", "image": jpeg_image(frame[0]), "photo": photo}
    return {"status": "available", "image": image["image"], "photo": photo}


def selection_photo_reference(payload):
    job, photo_id = payload.get("jobId"), payload.get("photoId")
    if not isinstance(job, str) or not re.fullmatch(r"gs-[a-f0-9]{32}", job) or not isinstance(photo_id, str) or not re.fullmatch(r"[a-f0-9]{20}", photo_id):
        raise ValueError("照片链接无效。")
    store = ledger()
    store.get(job)
    photos, references = captured_photos(store, job)
    return store, job, photo_id, photos, references


def selection_photo_batch(payload):
    job = payload.get("jobId")
    if not isinstance(job, str) or not re.fullmatch(r"gs-[a-f0-9]{32}", job):
        raise ValueError("照片批次链接无效。")
    store = ledger()
    row = store.get(job)
    spec = json.loads(row["spec"])
    if spec.get("kind") != "selection":
        raise ValueError("照片批次链接无效。")
    photos = batch_photos(store, job)
    return {"status": "ready", "jobId": job, "street": spec["street"],
            "streetLabel": selection_street_label(spec["street"], spec.get("streetLabel")),
            "state": row["state"], "photos": photos}


def audit_photo_batch(payload):
    from survey_plate_context import audit_pairs
    from survey_households import household_report
    store = ledger()
    job = payload.get("jobId")
    if not isinstance(job, str) or not re.fullmatch(r"gs-[a-f0-9]{32}", job):
        raise ValueError("照片批次链接无效。")
    row = store.get(job)
    spec = json.loads(row["spec"])
    if spec.get("kind") != "selection" or not spec.get("polygon"):
        raise ValueError("此调查没有选区。")
    if spec.get("cold"):
        return {"status": "unavailable", "reason": "cold_survey"}
    version = store.preview_version(job)
    if version[2]:
        return {"status":"paused"}
    if row["state"] != "complete" or not PHOTO_AUDIT.acquire(blocking=False):
        return {"status":"busy"}
    try:
        if not google_key() or not os.environ.get("OPENAI_API_KEY"):
            return {"status":"unavailable"}
        def reserve(kind):
            with store.write() as db:
                if store.preview_version(job, db) != version:
                    raise SurveyPause("paused")
                store.charge(db,job,"preview" if kind == "static" else kind)
        route = road_for(spec["street"])
        count = audit_pairs(store,route,spec,StreetClient(reserve),reserve)
        return {"status":"ready","checked":count,"counts":household_report(store,route,shape(spec["polygon"]))["counts"]}
    except SurveyPause as error:
        return {"status":"paused","reason":str(error)}
    finally:
        PHOTO_AUDIT.release()


def survey_households(payload, parse_selection):
    from survey_households import blind_check, household_report, in_selection, street_layout, totals

    store = ledger()
    if "jobId" in payload:
        job = payload["jobId"]
        if not isinstance(job, str) or not re.fullmatch(r"gs-[a-f0-9]{32}", job):
            raise ValueError("选区调查链接无效。")
        spec = json.loads(store.get(job)["spec"])
        if spec.get("kind") != "selection" or not spec.get("polygon"):
            raise ValueError("此调查没有选区。")
        street, area = spec["street"], shape(spec["polygon"])
        street_label = spec.get("streetLabel")
        try:
            route = road_for(street)
        except KeyError:
            route = None
        if route is None or spec.get("cold"):
            slots, missing = [], []
            if route:
                from map_range import satellite_range
                layout = satellite_range({"kind": "street"}, street, include_vision=False)
                slots, _, _, missing, _ = street_layout(route, Path(store.namespace), layout)
                slots = [s for s in slots if in_selection(s, area)]
                missing = [g for g in missing if area.intersects(shape(g))]
            return {"street": street, "streetLabel": selection_street_label(street, street_label),
                    "geometry": spec["polygon"], "scopeStatus": "cold_survey" if route else "road_unavailable",
                    "households": slots, "counts": totals(slots), "missingImagery": missing, "blindCheck": [],
                    "streetBatches": [], "registeredEntrances": [], "reviewedPlates": []}
    else:
        street = payload.get("street")
        street_label = street
        area = parse_selection(payload) if "geometry" in payload else None
        if street is None and area is not None:
            from map_range import satellite_snapshot
            from frontage_partition import saved_partitions
            _, (_, _, _, _, _, by_street, _, _) = satellite_snapshot()
            names = {name for name, fs in by_street.items() if any(f["properties"]["kind"] in ("house", "unresolved")
                     and area.intersects(shape(f["geometry"])) for f in fs)}
            names.update(d["street"] for d in saved_partitions(Path(store.namespace))
                         if d.get("street") and area.intersects(shape(d["outline"])))
            reports = [household_report(store, road_for(name), area) for name in sorted(names)]
            households = [s for r in reports for s in r["households"]]
            single_street = ({**reports[0], "streetLabel": selection_street_label(reports[0]["street"])}
                             if len(reports) == 1 else {})
            return {**single_street, "households": households, "counts": totals(households), "geometry": area.__geo_interface__,
                    "missingImagery": [g for r in reports for g in r["missingImagery"]],
                    "registeredEntrances": [e for r in reports for e in r["registeredEntrances"]],
                    "reviewedPlates": [p for r in reports for p in r["reviewedPlates"]],
                    "unlocatedReadings": [p for r in reports for p in r.get("unlocatedReadings", [])],
                    "streets": [r["street"] for r in reports], "blindCheck": blind_check(households)}
        if isinstance(street, str):
            street = survey_street_names(street)[0]
        if not isinstance(street, str) or street not in inventory()[0]:
            raise ValueError("请选择有效街道。")
        route = road_for(street)
    rep = household_report(store, route, area)
    return {**rep, "streetLabel": selection_street_label(street, street_label),
            "geometry": None if area is None else area.__geo_interface__,
            "blindCheck": blind_check(rep["households"])}


def camera_adjustment(value, original):
    """Bound a suggested view to the photographed panorama and nearby frontage."""
    if not isinstance(value, dict) or set(value) != {"heading", "pitch", "fov"}:
        raise ValueError("取景参数无效。")
    for key in ("heading", "pitch", "fov"):
        if type(value[key]) not in (int, float) or not math.isfinite(value[key]):
            raise ValueError("取景参数无效。")
    heading, pitch, fov = (round(value[key], 1) for key in ("heading", "pitch", "fov"))
    delta = (heading - original["heading"] + 180) % 360 - 180
    if not (0 <= heading < 360 and -42 <= pitch <= 35 and 8 <= fov <= 90
            and abs(delta) <= 60 and abs(pitch - original["pitch"]) <= 25):
        raise ValueError("请在原机位附近调整角度。")
    return {"heading": heading, "pitch": pitch, "fov": fov}


def street_step_stop(route, pose, heading, direction, references, client):
    """Find the next real panorama along this street, to one side of the current view."""
    origin = route.point(pose)
    line = min(route.road.geoms, key=lambda part: part.distance(origin))
    if line.distance(origin) > 12:
        return None
    station = line.project(origin)
    target_heading = (heading + (-90 if direction == "left" else 90)) % 360
    options = []
    for sign in (-1, 1):
        sample = line.interpolate(max(0, min(line.length, station + sign * 7)))
        if abs(line.project(sample) - station) < 3:
            continue
        bearing = azimuth(origin, sample)
        gap = abs((bearing - target_heading + 180) % 360 - 180)
        options.append((gap, sign))
    if not options:
        return None
    gap, sign = min(options)
    if len(options) == 1 and gap > 100:
        return None

    known = []
    for ref in references.values():
        stop = ref["pose"]
        if stop.get("pano") == pose.get("pano") or not isinstance(stop.get("point"), dict):
            continue
        point = route.point(stop)
        advance = (line.project(point) - station) * sign
        if line.distance(point) <= 8 and 3 <= advance <= 32:
            known.append((advance, stop))
    known.sort(key=lambda item: item[0])
    if known and known[0][0] <= 18:
        return known[0][1]

    for distance in (7, 12, 18, 25):
        next_station = station + sign * distance
        if not 0 <= next_station <= line.length:
            break
        point = route.coordinate(line.interpolate(next_station))
        stop = client.metadata(f"{point['lat']},{point['lng']}", radius=7)
        if not stop or stop["pano"] == pose["pano"]:
            continue
        actual = route.point(stop)
        advance = (line.project(actual) - station) * sign
        if line.distance(actual) <= 8 and 3 <= advance <= 32:
            return stop
    return known[0][1] if known else None


def selection_photo_step(payload):
    """Move to the next real Street View camera and save a fixed, unanalysed photo URL."""
    store, job, photo_id, photos, references = selection_photo_reference(payload)
    ref = references.get(photo_id)
    direction = payload.get("direction")
    if not ref or direction not in ("left", "right"):
        raise ValueError("街景移动方向无效。")
    camera = camera_adjustment(payload.get("camera"), ref["pose"])
    if not google_key():
        return {"status": "unavailable"}
    street = json.loads(store.get(job)["spec"])["street"]
    try:
        route = road_for(street)
    except KeyError:
        return {"status": "unavailable"}
    client = StreetClient(lambda kind: store.reserve_manual_preview(job, kind))
    try:
        stop = street_step_stop(route, ref["pose"], camera["heading"], direction, references, client)
        if not stop:
            return {"status": "no_next_view"}
        # A new camera position starts wide enough to show the house entrance, not only a gate crop.
        pose = {**stop, **camera, "fov": max(camera["fov"], 48)}
        prior_step = next((photo for photo in photos if photo["viewRole"] == "step"
                           and pose_id(references[photo["id"]]["pose"]) == pose_id(pose)), None)
        if prior_step:
            return {"status": "moved", "photo": prior_step, "href": prior_step["href"]}
        frame = client.image(pose)
        if not frame:
            return {"status": "unavailable"}
        remember_evidence_preview(frame, FULL)
        existing = next((photo for photo in photos if pose_id(references[photo["id"]]["pose"]) == pose_id(pose)
                         and references[photo["id"]]["digest"] == frame[1]), None)
        if existing:
            return {"status": "moved", "photo": existing, "href": existing["href"]}
        reading = {"state": "step_preview", "digest": frame[1], "marks": [], "door": None}
        step_id = store.save_photo_retake(job, photo_id, pose, frame[1], reading)
        updated, _ = captured_photos(store, job)
        photo = next(photo for photo in updated if photo["id"] == step_id)
        return {"status": "moved", "photo": photo, "href": photo["href"]}
    except SurveyPause as error:
        return {"status": "paused", "reason": str(error)}


def selection_photo_angle_preview(payload):
    store, job, photo_id, _, references = selection_photo_reference(payload)
    ref = references.get(photo_id)
    if not ref:
        raise ValueError("照片链接无效。")
    camera = camera_adjustment(payload.get("camera"), ref["pose"])
    if not google_key():
        return {"status": "unavailable"}
    pose = {**ref["pose"], **camera}
    client = StreetClient(lambda kind: store.reserve_manual_preview(job, kind))
    try:
        frame = client.image(pose)
    except SurveyPause as error:
        return {"status": "paused", "reason": str(error)}
    if not frame:
        return {"status": "unavailable"}
    return {"status": "available", "image": jpeg_image(frame[0]), "camera": camera}


def read_same_angle_inscription(image, archived_read, street):
    boxes = {tuple(m["box"]) for field in ("marks", "unlocatedMarks", "visualCandidates")
             for m in archived_read.get(field, []) if m.get("box")}
    if len(boxes) == 1:
        bounds = boxes.pop()
        if (len(bounds) == 4 and all(type(v) in (int, float) for v in bounds)
                and 0 <= bounds[0] < bounds[2] <= FULL[2] and 0 <= bounds[1] < bounds[3] <= FULL[3]):
            # The archived location guides a blind read of the current pixels.
            return focused_ocr(image, bounds, street, inscription=True)


def selection_photo_retake(payload):
    """Capture the user's exact camera angle and ask OpenAI for a fresh, unverified reading."""
    store, job, photo_id, _, references = selection_photo_reference(payload)
    ref = references.get(photo_id)
    if not ref:
        raise ValueError("照片链接无效。")
    camera = camera_adjustment(payload.get("camera"), ref["pose"])
    review = payload.get("forFeedback") is True
    if review and any(camera[k] != ref["pose"][k] for k in camera):
        raise ValueError("同角度反馈需要使用原照片的取景参数。")
    if review and ref["read"].get("surveyRole") == "review":
        photo_id = store.photo_retake(job, photo_id)["parentPhoto"]
        ref = references[photo_id]
    key = os.environ.get("OPENAI_API_KEY")
    if not google_key() or not key:
        return {"status": "unavailable", "reason": "missing_configuration"}
    pose = {**ref["pose"], **camera}
    client = StreetClient(lambda kind: store.reserve_manual_preview(job, kind))
    try:
        frame = client.image(pose)
        if not frame:
            return {"status": "unavailable", "reason": "no_image"}
        retake_id = (photo_id if review and frame[1] == ref["digest"] else
                     hashlib.sha256(encode([job, photo_id, pose, frame[1]]).encode()).hexdigest()[:20])
        prior = store.photo_retake(job, retake_id)
        street = json.loads(store.get(job)["spec"])["street"]
        prior_read = prior["read"] if prior else {}
        focused = None
        if (review and retake_id != photo_id and (not prior or prior_read.get("surveyRole") == "review")
                and not prior_read.get("marks") and not prior_read.get("visualCandidates")):
            focused = read_same_angle_inscription(frame[0], ref["read"], street)
        if retake_id != photo_id and not prior:
            accepted, hints = ocr_plates(frame[0], street)
            accepted = accepted or focused
            try:
                with count_vision_dispatches(lambda: store.reserve_manual_vision(job)):
                    reading = vision_reading(frame, pose, street, hints, key)
            except VisionError:
                if not accepted:
                    return {"status": "vision_failed"}
                reading = {"state": "vision_failed", "reader": "ocr", "digest": frame[1], "marks": []}
            accepted = accepted or retake_plaque_ocr(frame[0], pose, reading, street)
            if accepted and not reading.get("marks"):
                literal, bounds = accepted
                parsed = plate_number(literal, street)
                if parsed:
                    reading["visualCandidates"] = [{"number": parsed[0], "literal": literal,
                                                    "box": list(bounds), "reader": "ocr",
                                                    "ownership": "unconfirmed"}]
            if review:
                reading["surveyRole"] = "review"
            store.save_photo_retake(job, photo_id, pose, frame[1], reading)
        elif prior and prior_read.get("surveyRole") in (None, "review"):
            accepted = focused or retake_plaque_ocr(frame[0], pose, prior_read, street)
            if accepted and (parsed := plate_number(accepted[0], street)):
                store.add_retake_candidate(job, retake_id, frame[1], prior_read.get("surveyRole"),
                    {"literal": accepted[0], "number": parsed[0], "box": list(accepted[1]),
                     "reader": "ocr", "ownership": "unconfirmed"})
        photos, _ = captured_photos(store, job)
        photo = next(photo for photo in photos if photo["id"] == retake_id)
        preview = remember_evidence_preview(frame, FULL)
        return {"status": "saved", "image": preview["image"], "photo": photo,
                "href": photo["href"], "analysis": {"innerDoorVisible": photo["doorVisible"],
                                                     "readings": photo["readings"], "verified": False}}
    except SurveyPause as error:
        return {"status": "paused", "reason": str(error)}
    except VisionError:
        return {"status": "vision_failed"}


def reviewed_plate_cell(street, polygon, pose, bounds, partition_path):
    """Intersect the central half of the plate with the first visible house cell."""
    from map_range import satellite_selection

    if (len(bounds) != 4 or not all(type(v) in (int, float) and math.isfinite(v) for v in bounds)
            or not (0 <= bounds[0] < bounds[2] <= FULL[2] and 0 <= bounds[1] < bounds[3] <= FULL[3])):
        return None
    route = road_for(street)
    camera = route.point(pose)
    if route.road.distance(camera) > 12:
        return None
    left, top, right, bottom = bounds
    rays, geographic = [], []
    for fraction in (.25, .5, .75):
        heading, _ = image_ray(pose, left + fraction * (right - left), (top + bottom) / 2)
        endpoint = shifted(camera, heading, 35)
        rays.append(LineString([camera, endpoint]))
        end = route.coordinate(endpoint)
        geographic.append([(pose["point"]["lng"], pose["point"]["lat"]), (end["lng"], end["lat"])])
    selected = satellite_selection(shape(polygon), sightline=MultiLineString(geographic), partition_path=partition_path)
    if not selected or selected["frontage"].get("status") != "matched" or selected["frontage"].get("name") != street:
        return None
    cells = [(item["id"] if item.get("countBasis") else None, item["geometry"]) for item in selected["footprints"]]
    cells.extend((None, geometry) for geometry in selected["sightlineObstructions"])
    outlines = [(candidate, transform(shape(geometry), route.project, interleaved=False)) for candidate, geometry in cells]
    covered = union_all([outline for _, outline in outlines])
    for roof in getattr(route, "roofs", ()):
        if any(ray.intersects(roof) for ray in rays):
            elsewhere = roof.difference(covered)
            if not elsewhere.is_empty:
                outlines.append((None, elsewhere))
    locations = []
    for ray in rays:
        hits = sorted(((camera.distance(hit), candidate, hit) for candidate, outline in outlines
                       if not (hit := ray.intersection(outline)).is_empty), key=lambda item: item[0])
        if (not hits or hits[0][1] is None or not 4 <= hits[0][0] <= 30
                or len(hits) > 1 and hits[1][0] - hits[0][0] < 2):
            return None
        locations.append(hits[0])
    distance, candidate_id, intersection = locations[1]
    if any(hit[1] != candidate_id for hit in locations):
        return None
    entrance = nearest_points(camera, intersection)[1]
    return {"candidateId": candidate_id, "entrance": route.coordinate(entrance),
            "rayDistanceMeters": round(distance, 2), "box": list(bounds)}


def plate_cell_undisputed(shots, candidate_id, number):
    # A different read aimed at the same cell means the house position remains disputed.
    return not any(mark.get("number") and mark["number"] != number for shot in shots
                   if shot.get("candidateId") == candidate_id for mark in (shot.get("read") or {}).get("marks", []))


def photo_review_location(store, job, photo_id, literal, references):
    spec = json.loads(store.get(job)["spec"])
    if spec.get("kind") != "selection" or spec.get("cold") or not spec.get("polygon"):
        return None
    ref = references[photo_id]
    boxes, number = photo_mark_boxes(ref["read"], literal), plate_number(literal, spec["street"])
    if not number or len(boxes) != 1:
        return None
    cell = reviewed_plate_cell(spec["street"], spec["polygon"], ref["pose"], boxes.pop(), Path(store.namespace))
    shots = (shot for task in store.tasks(job) for shot in json.loads(task["work"] or "{}").get("shots", {}).values())
    return {**cell, "houseNumber": number[0]} if cell and plate_cell_undisputed(shots, cell["candidateId"], number[0]) else None


@contextmanager
def survey_evidence_db():
    """Read committed photo evidence without initializing or locking the campaign for writing."""
    path = ledger_path().resolve()
    if not path.is_file() and not os.environ.get("ALAMAT_SURVEY_DB"):
        path = path.parent / "house-surveys" / "archive" / "google-survey.sqlite3"
    if not path.is_file():
        yield None
        return
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        yield db


@lru_cache(maxsize=48)
def checkpoint_shots(work):
    return tuple(json.loads(work or "{}").get("shots", {}).items())


def checkpoint_photos(db, job):
    return [item for row in db.execute("SELECT work FROM segments WHERE job=? ORDER BY seq", (job,))
            for item in checkpoint_shots(row["work"])]


def fixed_photo_reference(db, job, photo_id, shots):
    for key, shot in shots:
        read = shot.get("read") or {}
        if read.get("digest") and shot.get("pose") and captured_photo_id(job, key, read["digest"]) == photo_id:
            return {"pose": shot["pose"], "digest": read["digest"], "read": read}
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='survey_photo_retakes'").fetchone():
        return None
    row = db.execute("SELECT pose,digest,reading FROM survey_photo_retakes WHERE job=? AND id=?", (job, photo_id)).fetchone()
    if row:
        return {"pose": json.loads(row["pose"]), "digest": row["digest"], "read": json.loads(row["reading"])}
    return None


def photo_geometry_revision(path):
    from frontage_partition import saved_partitions
    from satellite_frontage import capture_versions
    from satellite_vision import review_path

    versions = capture_versions()
    reviews = review_path(versions, {}).parent.glob("*.json")
    stamps = []
    for review in reviews:
        try:
            stamps.append((str(review), review.stat().st_mtime_ns))
        except FileNotFoundError:
            continue
    return versions, tuple(sorted(stamps)), encode(saved_partitions(path))


@lru_cache(maxsize=96)
def current_plate_cell(path, street, polygon, pose, bounds, revision):
    # The key includes every mutable source used by satellite_selection, including hand-drawn dividers.
    return reviewed_plate_cell(street, json.loads(polygon), json.loads(pose), bounds, path)


def current_photo_review_location(path, verification, number):
    """Revalidate a saved operator estimate against the original fixed frame and current obstructions."""
    proof = verification.get("surveyProof") or {}
    if proof.get("method") != "operator_photo_feedback" or proof.get("locationMethod") != "plate_ray_to_satellite_cell":
        return None
    job, photo_id, literal = (proof.get(key) for key in ("jobId", "photoId", "literal"))
    evidence = proof.get("evidence") or []
    if not (job and photo_id and literal and proof.get("candidateId") and len(evidence) == 1):
        return None
    plate = evidence[0].get("plate") or {}
    path = Path(path).resolve()
    with survey_evidence_db() as db:
        if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE name='survey_photo_feedback'").fetchone():
            return None
        row = db.execute("""SELECT j.spec,r.action,r.literal FROM jobs j JOIN survey_photo_feedback r ON r.job=j.id
            WHERE j.namespace=? AND j.id=? AND r.photo=? ORDER BY r.revision DESC LIMIT 1""",
                         (str(path), job, photo_id)).fetchone()
        if not row or row["action"] != "correct" or row["literal"] != literal:
            return None
        spec = json.loads(row["spec"])
        if spec.get("kind") != "selection" or spec.get("cold") or not spec.get("polygon") or spec.get("street") not in inventory()[0]:
            return None
        parsed = plate_number(literal, spec["street"])
        if not parsed or parsed[0] != number:
            return None
        shots = checkpoint_photos(db, job)
        ref = fixed_photo_reference(db, job, photo_id, shots)
    if not ref or plate.get("digest") != ref["digest"] or plate.get("pose") != ref["pose"]:
        return None
    if not independent_photo_evidence_current(path, proof):
        return None
    boxes = photo_mark_boxes(ref["read"], literal)
    if len(boxes) != 1 or not plate_cell_undisputed((shot for _, shot in shots), proof["candidateId"], number):
        return None
    bounds, = boxes
    if plate.get("bounds") not in (list(bounds), FULL):
        return None
    cell = current_plate_cell(path, spec["street"], encode(spec["polygon"]), encode(ref["pose"]),
                              bounds, photo_geometry_revision(path))
    if not cell or cell["candidateId"] != proof["candidateId"] or not verification.get("entrance"):
        return None
    # evidence_pin rounds coordinates to six decimals when saving the official entrance.
    entrance = verification["entrance"]
    if any(abs(cell["entrance"][key] - entrance[key]) > .00000051 for key in ("lng", "lat")):
        return None
    return {**cell, "houseNumber": number}


def independent_replacement_location(path, street, number, entrance, proof):
    """A displaced saved estimate requires the collector's two distinct, still-accepted physical views."""
    if proof.get("method") != "google_independent_views" or not proof.get("jobId") or street not in inventory()[0]:
        return False
    parsed = plate_number(proof.get("literal"), street)
    if not parsed or parsed[0] != number or not proof.get("evidence") or not independent_photo_evidence_current(path, proof):
        return False
    with survey_evidence_db() as db:
        if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE name='jobs'").fetchone():
            return False
        job = proof["jobId"]
        row = db.execute("SELECT spec FROM jobs WHERE namespace=? AND id=?", (str(path.resolve()), job)).fetchone()
        if not row:
            return False
        spec = json.loads(row["spec"])
        if spec.get("street") != street or spec.get("cold"):
            return False
        shots = checkpoint_photos(db, job)
    route, views = road_for(street), []
    target = route.point({"point": entrance})
    for group in proof["evidence"]:
        plate = group.get("plate") or {}
        pose, digest, bounds = (plate.get(k) for k in ("pose", "digest", "bounds"))
        if (not pose or not pose.get("pano") or not digest or not bounds or len(bounds) != 4
                or group.get("literal") != proof["literal"]):
            continue
        matched = False
        for _, shot in shots:
            read = shot.get("read") or {}
            if shot.get("pose") != pose or read.get("digest") != digest:
                continue
            door = read.get("contextDoor") or ({"pose": pose, "digest": digest, "bounds": read["door"]}
                                                  if read.get("door") else None)
            matched = any(mark.get("literal") == proof["literal"] and mark.get("number") == number
                          and mark.get("box") == bounds and not mark.get("rawLiteral")
                          and (group.get("gate") and group["gate"] == mark.get("gate")
                               or door and door == group.get("innerDoor")) for mark in read.get("marks", []))
            if matched:
                break
        if not matched:
            continue
        camera = route.point(pose)
        heading, _ = image_ray(pose, *center(bounds))
        ray = LineString([camera, shifted(camera, heading, 40)])
        if ray.distance(target) > 3 or camera.distance(target) < 3:
            continue
        if any(pose["pano"] != pano and digest != prior_digest and camera.distance(prior_camera) >= 3
               for pano, prior_digest, prior_camera in views):
            return True
        views.append((pose["pano"], digest, camera))
    return False


def operator_reviewed_plates(path, entrances, coverage):
    """Keep confirmed text visible in its source selection when no accepted pin represents that photo."""
    registered = {(p.get("jobId"), p.get("photoId")) for r in entrances
                  if (p := r.get("surveyProof") or {}).get("method") == "operator_photo_feedback"}
    registered.update((s["jobId"], s["photoId"]) for r in entrances for s in r.get("operatorPhotoSupports", []))
    plates = []
    with survey_evidence_db() as db:
        if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE name='survey_photo_feedback'").fetchone():
            return plates
        rows = db.execute("""SELECT j.id,j.spec,f.photo,f.literal FROM jobs j JOIN survey_photo_feedback f ON f.job=j.id
            WHERE j.namespace=? AND coalesce(json_extract(j.spec,'$.cold'),0)=0 AND f.action='correct' AND NOT EXISTS
              (SELECT 1 FROM survey_photo_feedback newer WHERE newer.job=f.job AND newer.photo=f.photo AND newer.revision>f.revision)
            ORDER BY j.id,f.revision""", (str(Path(path).resolve()),))
        last_job, shots = None, []
        for row in rows:
            job, photo = row["id"], row["photo"]
            if (job, photo) in registered:
                continue
            spec = json.loads(row["spec"])
            if spec.get("kind") != "selection" or not spec.get("polygon") or not spec.get("street"):
                continue
            literal = row["literal"]
            parsed = plate_number(literal, spec["street"]) if isinstance(literal, str) else None
            if not parsed:
                continue
            if last_job != job:
                last_job, shots = job, checkpoint_photos(db, job)
            ref = fixed_photo_reference(db, job, photo, shots)
            if not ref:
                continue
            read = ref["read"]
            visible = photo_literals([*read.get("marks", []), *read.get("unlocatedMarks", []), *read.get("visualCandidates", [])])
            if literal not in visible:
                continue
            plate = {"id": f"survey-photo/{job}/{photo}", "jobId": job, "photoId": photo,
                     "street": spec["street"], "houseNumber": parsed[0], "plateText": literal,
                     "reviewHref": photo_review_href(job, photo), "selectionGeometry": spec["polygon"],
                     "postcode": coverage["postcode"], "locality": coverage["locality"]}
            boxes = photo_mark_boxes(read, literal)
            if len(boxes) == 1 and spec["street"] in inventory()[0]:
                left, top, right, bottom = boxes.pop()
                pose, route = ref["pose"], road_for(spec["street"])
                heading, _ = image_ray(pose, (left + right) / 2, (top + bottom) / 2)
                camera = route.point(pose)
                points = [route.coordinate(shifted(camera, heading, distance)) for distance in (4, 30)]
                scope = shape(spec["polygon"]).intersection(LineString([(p["lng"], p["lat"]) for p in points]))
                if not scope.is_empty:
                    plate["photoSightline"] = mapping(scope)
            plates.append(plate)
    return plates


def promote_photo_review(store, job, photo_id, literal, references):
    location = photo_review_location(store, job, photo_id, literal, references)
    if location is None:
        return {"status": "location_pending"}
    spec = json.loads(store.get(job)["spec"])
    pose = references[photo_id]["pose"]
    viewpoint = {"pano": pose["pano"], "point": pose["point"], "heading": pose["heading"],
                 "pitch": pose["pitch"], "zoom": round(max(0, min(5, math.log2(180 / pose["fov"]))), 2)}
    proof = {"jobId": job, "method": "operator_photo_feedback", "photoId": photo_id,
             "candidateId": location["candidateId"], "literal": literal,
             "locationMethod": "plate_ray_to_satellite_cell", "outlineStatus": "estimated",
             "evidence": [{"plate": {"pose": pose, "digest": references[photo_id]["digest"],
                                     "bounds": location["box"]}}]}
    try:
        result = save_map_entrance({"street": spec["street"], "houseNumber": location["houseNumber"],
                                    "entrance": location["entrance"], "viewpoint": viewpoint},
                                   Path(store.namespace), boundary=road_for(spec["street"]).boundary,
                                   survey_proof=proof)
    except (ValueError, ClaimConflict, EntranceEvidenceError) as error:
        LOG.warning("Photo review %s could not be placed: %s", photo_id, error)
        return {"status": "location_pending"}
    if result["status"] != "saved":
        return {"status": "location_pending"}
    if result.get("photoAttached") is False:
        return {"status": "address_already_registered", "addressId": result["addressId"]}
    return {"status": "registered", "addressId": result["addressId"], **location}


def selection_photo_feedback(payload):
    """Persist the user's judgement without fetching another Google photo."""
    store, job, photo_id, photos, references = selection_photo_reference(payload)
    if photo_id not in references:
        raise ValueError("照片链接无效。")
    photo = next(photo for photo in photos if photo["id"] == photo_id)
    action, literal, note, revision = (payload.get(key) for key in ("action", "literal", "note", "revision"))
    camera = payload.get("camera")
    if (not isinstance(action, str) or action not in {"correct", "unreadable", "missed", "other", "streetview_missing", "pending", "angle"}
            or not isinstance(note, str) or len(note) > 1000
            or (literal is not None and (not isinstance(literal, str) or len(literal) > 32))
            or (revision is not None and (type(revision) is not int or revision < 1))
            or (action == "other" and not note.strip()) or (action == "angle" and camera is None)):
        raise ValueError("复查内容无效。")
    if camera is not None:
        camera = camera_adjustment(camera, references[photo_id]["pose"])
    if action == "correct" and len(photo["readings"] or photo["candidateReadings"]) != 1:
        return {"status": "invalid_number"}
    if action == "missed":
        street = json.loads(store.get(job)["spec"])["street"]
        literal = plate_text(literal, street)
        if not literal or not plate_number(literal, street):
            return {"status": "invalid_number"}
    elif action == "correct":
        literal = (photo["readings"] or photo["candidateReadings"])[0]
    else:
        literal = None
    if action == "streetview_missing" and not note.strip():
        note = "Google Street View 未拍到可核对的房屋入口；门牌与位置只能作为推测。"
    saved = store.save_photo_feedback(job, photo_id, revision, action, literal,
                                      "" if action == "pending" else note.strip(),
                                      None if action == "pending" else camera)
    if saved["status"] != "saved":
        return saved
    with store.write() as db:
        latest = db.execute("SELECT max(revision) FROM survey_photo_feedback WHERE job=? AND photo=?", (job, photo_id)).fetchone()[0]
        if latest != saved["revision"]:
            return {"status": "stale"}
        if action == "correct":
            saved["registry"] = promote_photo_review(store, job, photo_id, literal, references)
        elif photo["feedback"]["action"] == "correct":
            saved["registry"] = {"status": "withdrawn", "count": revoke_photo_review_entrance(
                Path(store.namespace), job, photo_id)}
    if action != "angle":
        from survey_households import household_report
        street = json.loads(store.get(job)["spec"])["street"]
        polygon = json.loads(store.get(job)["spec"]).get("polygon")
        if street in inventory()[0] and polygon and inventory()[3].intersects(shape(polygon)):
            saved["householdRevision"] = household_report(store, road_for(street))["revision"]
    return saved


def apply_household_report(store, spec, result):
    """Resolve derived numbers against today's frontages and feedback, including archived jobs."""
    from survey_households import household_report
    from street_survey import in_segment, projected
    report = result.get("report")
    if not report or spec.get("cold") or spec.get("street") not in inventory()[0]:
        return result
    route = road_for(spec["street"])
    area = shape(spec["polygon"]) if spec.get("polygon") else None
    boundary = inventory()[3]
    positions = [r.get("point") or r.get("displayPoint") for r in report["doors"]]
    positioned = [Point(p["lng"], p["lat"]) for p in positions if p]
    if (area is not None and not area.intersects(boundary)) or (area is None and positioned and not any(boundary.covers(p) for p in positioned)):
        return result
    current = household_report(store, route, area)
    slots = [s for s in current["households"] if in_segment(route.road, projected(s["point"], route.project), spec.get("span"))]
    inferred = [{**{k:s[k] for k in ("slotId","point","number","status","side","anchors","between")},
                 "neighbors":[a["number"] for a in s["anchors"]]} for s in slots if s["status"] == "inferred"]
    rows = [r for r in report["doors"] if r["status"] != "inferred"]
    report["doors"] = rows + inferred
    if inferred or "inferred" in report["counts"]:
        report["counts"]["inferred"] = len(inferred)
    report["householdCounts"] = {k: sum(s["status"] == k for s in slots) for k in ("verified","inferred","pending","conflict","gap")}
    report["householdRevision"] = current["revision"]
    if spec["kind"] == "selection":
        report["reviewedPlates"] = current["reviewedPlates"]
        result["reviewedPlates"] = current["reviewedPlates"]
        report["unlocatedReadings"] = result["unlocatedReadings"] = current.get("unlocatedReadings", [])
    if spec["kind"] == "address" and result.get("status") not in ("verified", "conflict"):
        row = next((s for s in inferred if s["number"] == spec.get("number")), None)
        if row:
            result.update(status="inferred", observed=row)
        elif result.get("status") == "inferred":
            result.update(status="needs_evidence", observed={})
    return result


def snapshot(store, job):
    response = job_snapshot(store, job)
    result = response.get("result") or {}
    if result.get("report") or response.get("surveyReport"):
        spec = json.loads(store.get(job)["spec"])
        apply_household_report(store, spec, result if result.get("report") else {"report":response["surveyReport"]})
    return response


def job_snapshot(store, job):
    row = store.get(job)
    common = {"jobId":job,"durable":True}
    usage, budget = store.stats(job)
    spec = json.loads(row["spec"])
    reviews = selection_photo_reviews(store, job, spec) if spec["kind"] == "selection" else []
    if spec["kind"] == "frontage":
        result = json.loads(row["result"]) if row["state"] == "complete" and row["result"] else None
        if row["state"] == "paused" and row["reason"] == "engine_error":
            result = json.loads(row["result"]) if row["result"] else {}
        if result is None:
            result = frontage_result(store, job, spec)
        else:
            refresh_frontage_pins(store, job, spec, result)
        result = {**result, "requests": usage, "budget": budget}
        if row["state"] in ("complete", "paused"):
            return {**common, "status": row["state"], "reason": row["reason"], "budget": budget, "result": result}
        return {**common, "status": "running", "progress": row["progress"] or "正在准备逐户调查",
                "budget": budget, "frontageResult": result}
    if row["state"]=="complete":
        result = stored_result(store, row)
        result["budget"] = budget
        if result.get("report"):
            result["report"]["budget"] = budget
        if reviews:
            result["photoReviews"] = reviews
        return {**common,"status":"complete","result":result}
    if row["state"]=="paused":
        result = checkpoint_result(store, row)
        if reviews:
            result = {**(result or {}), "photoReviews": reviews}
        return {**common,"status":"paused","reason":row["reason"],"budget":budget,"requests":usage,
                "result":result}
    counts = f"Google {usage.get('static',0)+usage.get('metadata',0)} · OpenAI {usage.get('vision',0)+usage.get('agent',0)}"
    result = {**common,"status":"running","progress":(row["progress"] or "正在准备沿街调查")+" · "+counts,"budget":budget}
    if spec.get("doorFirst"):
        route = road_for(spec["street"])
        report = make_report(store, job, route, spec, partial_parts(route, store.tasks(job)))
        if reviews:
            report["photoReviews"] = reviews
        result.update(surveyReport=report, knownEntrances=as_result(spec, report)["entrances"])
    if spec["kind"] == "area":
        children = area_children(store, job)
        result["surveyReports"] = area_result(row, completed_reports(store, children))["reports"]
        working = next((c for c in children if c["state"]=="running"),None)
        result["progress"] = (working["progress"] if working and working["progress"] else "正在核对分街调查进度")+f" · Google {budget['google']} · OpenAI {budget['openai']}"
    return result


def checkpoint_result(store, row):
    if row["reason"] == "engine_error" and not row["result"]:
        return None
    spec = json.loads(row["spec"])
    if spec["kind"] == "area" or row["reason"] == "engine_error":
        # A failed checkpoint must remain pollable without retrying the same image processing.
        return stored_result(store, row, recover_evidence=False) or None
    tasks = store.tasks(row["id"])
    if not tasks:
        return stored_result(store, row) if row["result"] else None
    try:
        route = road_for(spec["street"])
    except KeyError:
        return stored_result(store, row, recover_evidence=False) or None
    return as_result(spec, make_report(store, row["id"], route, spec, partial_parts(route, tasks)))


def archived_frame_current(store, job_id, frame):
    return independent_photo_evidence_current(Path(store.namespace), {"jobId": job_id, "evidence": [{"plate": frame}]})


def restore_stored_report(store, job, report):
    changed = restore_conflicts(report)
    if not report.get("cold") and any(is_registered_photo_pin(r) for r in report.get("doors", [])):
        spec = json.loads(job["spec"])
        try:
            route = road_for(report["street"])
        except KeyError:
            # An archived road can disappear from the catalogue. Its photo pins still depend on the registry.
            addresses = list_map_addresses({}, Path(store.namespace))["records"]
            locations = {r["addressId"]: r["point"] for r in report["doors"] if r.get("addressId") and r.get("point")}
            live = [registered_row(r) for r in addresses if r["entrance"] == locations.get(r["id"])
                    and r.get("surveyStreet", r["street"]) == report["street"]]
        else:
            live = records_for(Path(store.namespace), route, spec)
        changed = refresh_reviewed_pins(report, live, lambda f: archived_frame_current(store, job["id"], f)) or changed
    if not changed:
        return False
    if job["state"] == "complete" and "identifiedFrontages" in report["counts"]:
        with closing(store.connect()) as db:
            rows = db.execute("""SELECT CASE WHEN json_valid(result) THEN json_extract(result,'$.gates') END
                                 FROM segments WHERE job=? AND result IS NOT NULL ORDER BY seq""", (job["id"],))
            groups = [json.loads(raw) if raw else None for raw, in rows]
        if groups and all(isinstance(group, list) for group in groups):
            try:
                project = road_for(report["street"]).project
            except KeyError:
                return True  # The archived street can outlive its entry in the local road catalogue.
            gates = measured_gates(groups, project)
            report["counts"].update(frontage_counts(report["doors"], gates, project))
    return True


def stored_result(store, job, *, recover_evidence=True):
    spec = json.loads(job["spec"])
    if spec["kind"] == "area":
        children = area_children(store, job["id"])
        return area_result(job, completed_reports(store, children)) if children or job["result"] else {}
    result = json.loads(job["result"]) if job["result"] else {}
    report = result.get("report",{})
    if restore_stored_report(store, job, report):
        # Rebuild derived address/selection fields, including any formerly returned verified pin.
        result.pop("entrance", None)
        result.pop("viewpoint", None)
        result.update(as_result(spec, report))
    if not recover_evidence:
        return result
    missing = {r["number"]:r for r in report.get("doors",[]) if (r.get("observedLiteral") or r["status"]=="read")
               and not r.get("reading")}
    recover = report and spec["kind"] == "selection" and spec.get("doorFirst") and spec.get("polygon")
    tasks = store.tasks(job["id"]) if missing or recover else []
    if not tasks:
        return result
    try:
        route = road_for(spec["street"])
    except KeyError:
        return result
    if missing:
        shots = {}
        for task in tasks:
            shots.update(json.loads(task["work"]).get("shots",{}))
        observations,_ = gather_observations(route,shots)
        for number,row in missing.items():
            items = [i for i in observations.get(number,[]) if i["literal"]==(row.get("observedLiteral") or row["literal"])
                     and (spec.get("cold") or archived_frame_current(store, job["id"], i["capture"]))]
            if items:
                row.update(cameras=len({i["pano"] for i in items}),reading=items[0]["capture"])
    if recover:
        doors = report.get("doors", [])
        new_reads = recover_selection_reads(route, shape(spec["polygon"]), tasks,
                                           {row["number"] for row in doors})
        if not spec.get("cold"):
            new_reads = [r for r in new_reads if archived_frame_current(store, job["id"], r["reading"])]
        if new_reads:
            report["doors"] = sorted(doors + new_reads, key=lambda row: (len(row["number"]), row["number"]))
            for count in ("read", "pending"):
                report["counts"][count] += len(new_reads)
    return result


def operation(payload):
    store = ledger()
    job = payload["jobId"]
    op = payload["operation"]
    if op in ("pause","cancel","resume"):
        try:
            store.control(job,resume=op=="resume")
        except SurveyHeld:
            return {**snapshot(store,job), "reason": "global_hold"}
    elif op != "poll":
        raise ValueError("不支持的调查操作。")
    if op == "resume":
        ensure_worker(store)
    return snapshot(store,job)


def current_result(store, row):
    if row["state"] == "complete":
        return stored_result(store, row)
    return checkpoint_result(store, row) or {}


def saved_report(payload):
    store = ledger()
    spec = street_spec(payload)
    key = store.identity(spec)
    try:
        row = store.get(key)
    except ValueError:
        return None
    result = current_result(store, row)
    if result.get("report"):
        apply_household_report(store, spec, result)
        result["report"]["budget"] = store.stats(key)[1]
    return {"report":result.get("report"),"jobId":key,"state":row["state"],"reason":row["reason"]}


def evidence(payload):
    store = ledger()
    version = store.preview_version(payload["jobId"])
    job = store.get(payload["jobId"])
    spec = json.loads(job["spec"])
    frontage = spec["kind"] == "frontage"
    if frontage:
        snap = snapshot(store, job["id"])
        survey = snap.get("result", snap.get("frontageResult", {}))
        rows = survey.get("houses", []) + survey.get("clues", [])
        row = next((r for r in rows if r["candidateId"] == payload.get("candidateId") and r.get("evidenceId")
                    and r["evidenceId"] == payload.get("evidenceId")), None)
        if row and row.get("savedPhoto") and not row.get("evidence"):
            images = uploaded_plate_views(Path(store.namespace), spec["postcode"], spec["range"]["locality"],
                                         spec["street"], row["number"])
            if len(images) == 1 and photo_identity(images[0]["plate"]) == row["savedPhoto"]:
                return {"status": "available", "facade": images[0]["plate"]}
            return {"status": "unavailable"}
    else:
        result = current_result(store, job)
        report = result.get("report",{})
        row = next((r for r in report.get("doors",[]) if r["number"]==payload.get("number")),None)
    if not row:
        return {"status":"unavailable"}
    proof = row.get("evidence",[]) or row.get("surveyProof",{}).get("evidence",[])
    observations = row.get("observations", []) if not proof else []
    photo_refs = proof or observations
    refs = [item["plate"] for item in photo_refs] or ([row["reading"]] if row.get("reading") else [])
    attempts = row.get("attempts", []) if frontage else []
    if frontage and "attempt" in payload:
        attempts = [shot for shot in attempts if shot["role"] == payload["attempt"]]
        if not attempts:
            return {"status":"unavailable"}
    if not (refs or attempts) or not google_ready():
        return {"status":"unavailable"}
    client = StreetClient(lambda kind:store.reserve_preview(job["id"],kind,separate=frontage,expected=version))
    photos = []
    try:
        if attempts:
            for shot in attempts:
                if not shot["digest"]:
                    continue
                ref = {"pose": shot["pose"], "digest": shot["digest"]}
                full = evidence_preview(client, {**ref, "bounds": FULL})
                if not full:
                    return {"status": "imagery_changed"}
                bounds = shot["plaque"]
                crop = evidence_preview(client, {**ref, "bounds": bounds}) if bounds else None
                photo = {"image": full["image"], "box": [0, 0, 0, 0], "attempt": shot["role"],
                         "reason": shot["reason"], "literal": shot["literal"], "source": "Google Street View",
                         "cropReread": shot.get("cropReread", False),
                         "capturedAt": shot["pose"].get("date"), "credit": shot["pose"].get("credit")}
                if crop:
                    x, y, right, bottom = bounds
                    photo.update(detail=crop["detail"], box=[v / FULL[2] for v in (x, y, right-x, bottom-y)])
                photos.append(photo)
            return {"status": "available" if photos else "unavailable",
                    "facade": {"literal": row.get("literal"), "source": "Google Street View", "photos": photos}}
        for index, ref in enumerate(refs):
            images = evidence_preview(client, ref)
            if not images:
                if observations:
                    continue
                return {"status":"imagery_changed"}
            pose = ref["pose"]
            photo = {**images,"source":"Google Street View",
                     "credit":pose.get("credit") or "Google","capturedAt":pose.get("date")}
            opening = (photo_refs[index].get("gate") if photo_refs else row.get("readingGate")) if frontage else None
            if opening and opening.get("wholeOpening"):
                try:
                    context = evidence_preview(client, {"pose": opening["pose"], "digest": opening["digest"], "bounds": opening["box"]})
                except SurveyPause:
                    context = None
                if context:
                    photo["opening"] = context["detail"]
            photos.append(photo)
    except SurveyPause as error:
        return {"status":"paused","reason":str(error)}
    if not photos:
        return {"status": "imagery_changed"}
    return {"status":"available","facade":{"literal":row.get("observedLiteral") or row["literal"],
            **({"rawLiteral":row["rawLiteral"]} if row.get("rawLiteral") else {}),
            "source":"Google Street View","photos":photos}}


def review_pilot(payload):
    store = ledger()
    job = store.get(payload["jobId"])
    spec = json.loads(job["spec"])
    if (job["state"]!="complete" or spec not in [street_spec({"street":s,"segment":b}) for s,b in pilots().items()]
            or type(payload.get("passed")) is not bool):
        raise ValueError("请选择已完成的正式试跑记录。")
    with store.write() as db:
        report = stored_result(store, job, recover_evidence=False)["report"]
        door = next((d for d in report["doors"] if d.get("addressId")==payload.get("addressId")
                     and d["status"] in ("verified","reused") and not survey_conflict(d) and d.get("evidence")),None)
        if not door:
            raise ValueError("没有可供独立复核的实证记录。")
        db.execute("INSERT OR REPLACE INTO reviews VALUES(?,?,?)",(job["id"],door["addressId"],int(payload["passed"])))
        area_id = store.identity({"kind":"area"})
        if not store.is_held(db):
            db.execute("""UPDATE jobs SET state='queued',reason=NULL WHERE id=? AND state='paused'
                       AND id NOT IN (SELECT job FROM survey_hidden_progress)
                       AND reason IN ('pilot_review_required','pilot_false_positive')""",(area_id,))
    ensure_worker(store)
    return {"status":"reviewed","passed":payload["passed"]}


def pending_jobs():
    if not ledger_path().exists():
        return []
    store = ledger()
    return [{"jobId":job,"state":state,"spec":spec} for job,spec,state in store.active() if spec["kind"] in ("street","area")]


def ensure_worker(store=None):
    if store is None:
        if not ledger_path().exists():
            return
        store = ledger()
    key = (store.path,store.namespace)
    with LOCK:
        if key in WORKERS and WORKERS[key][0].is_alive():
            WORKERS[key][1].set()
            return
        wake = Event()
        worker = Thread(target=work_loop,args=(store,wake),name="Google street survey",daemon=True)
        WORKERS[key] = (worker,wake)
        worker.start()


def work_loop(store, wake):
    while True:
        task = store.claim()
        if not task:
            wake.wait(1)
            wake.clear()
            continue
        job, owner, spec = task
        try:
            if spec["kind"]=="area":
                step_area(store,job,owner)
            else:
                step_street(store,job,owner,spec)
        except Exception as error:
            if isinstance(error,SurveyPause):
                reason = str(error)
            else:
                LOG.exception("Street survey failed for %s", job)
                reason = "engine_error"
            if reason=="detached":
                continue
            result = None
            try:
                if spec["kind"] == "frontage" and reason == "engine_error":
                    result = frontage_result(store, job, spec)
                elif spec["kind"] not in ("area", "frontage"):
                    route = road_for(spec["street"])
                    parts = partial_parts(route, store.tasks(job))
                    result = as_result(spec, make_report(store, job, route, spec, parts))
            except Exception:
                # The failure may be in the report itself. Its job must still release the worker.
                LOG.exception("Could not build a paused survey report for %s", job)
                reason = "engine_error"
            try:
                store.transition(job,owner,"paused",reason=reason,result=result)
            except SurveyPause:
                pass


def mapped_selection_aims(route, area):
    from map_range import satellite_selection

    selected = satellite_selection(area)
    if not selected or selected["frontage"].get("name") != route.street or selected["frontage"]["status"] != "matched":
        return {}
    features = [{"geometry": outline["geometry"], "properties": {"kind": "house", "id": outline["id"]}}
                for outline in selected["footprints"]]
    return frontage_aims(route, features)


def frontage_aims(route, features):
    frontages = StreetFrontages(route, {"range": {"geometry": {"features": features}}}, {})
    return {span: [{"station": station, "side": side, "point": route.coordinate(aim), "candidateId": key}
                   for station, side, aim, key in sorted(targets, key=lambda t: t[0])]
            for span, targets in frontages.targets.items()}


def learned_camera_angles(store, street):
    """Read yield by approach angle on other streets. Neither the numbers nor their locations transfer."""
    with closing(store.connect()) as db:
        jobs = db.execute("""SELECT id,json_extract(spec,'$.street') AS street FROM jobs WHERE namespace=?
            AND json_extract(spec,'$.kind')='selection' AND json_extract(spec,'$.doorRevision')>=14
            AND coalesce(json_extract(spec,'$.cold'),0)=0 AND json_extract(spec,'$.street')!=? ORDER BY rowid""",
            (store.namespace, street)).fetchall()
    shots = {}
    for job in jobs:
        try:
            route = road_for(job["street"])
        except KeyError:
            continue
        photos, refs = captured_photos(store, job["id"], records=[])
        wide = {(pose_id(refs[p["id"]]["pose"]), refs[p["id"]].get("candidateId")): p for p in photos
                if p["viewRole"] in ("wide", "wide_retry") and refs[p["id"]].get("aim")}
        origin_by_photo = {}
        for p in photos:
            ref = refs[p["id"]]
            role = p["viewRole"]
            if role == "retake" or p.get("parentPhoto") and role in ("wide", "wide_retry", "detail"):
                original = origin_by_photo.get(p.get("parentPhoto"))
            elif role in ("wide", "wide_retry"):
                original = p if ref.get("aim") else None
            elif role == "detail":
                context = ref["read"].get("firstPose")
                original = wide.get((pose_id(context), ref.get("candidateId"))) if context else None
            else:
                continue
            if not original:
                continue
            parent = refs[original["id"]]
            if ref["pose"]["pano"] != parent["pose"]["pano"]:
                continue
            origin_by_photo[p["id"]] = original
            aim = route.point({"point": parent["aim"]})
            camera = route.point(parent["pose"])
            line = min(route.road.geoms, key=aim.distance)
            feedback = p["feedback"]
            reviewed = feedback["action"] in ("correct", "missed", "unreadable", "streetview_missing")
            if role == "retake":
                if not reviewed:
                    continue
                # The operator may have turned toward a neighbor without moving panoramas.
                # A marked plate gives its own ray. For a typed correction only the view center is known.
                heading = ref["pose"]["heading"]
                if feedback["action"] == "correct":
                    boxes = photo_mark_boxes(ref["read"], feedback["literal"])
                    if len(boxes) != 1:
                        continue
                    heading, _ = image_ray(ref["pose"], *center(next(iter(boxes))))
                hit = point_on_row(line, aim, camera, heading)
                if hit is None or hit.distance(aim) > 2:
                    continue
            band = frontage_angle_band(line, camera, aim)
            # One wide view and its close-up are one observation, even across repeated batches.
            key = (job["street"], pose_id(parent["pose"]), parent["digest"])
            if reviewed:
                outcome = (feedback["revision"], feedback["action"] in ("correct", "missed"))
            else:
                read = ref["read"]
                located = not read.get("unassignedPlate") and any(not m.get("rawLiteral") for m in read.get("marks", []))
                outcome = (0, located and bool(original["doorVisible"] or role == "detail"))
            shots[key] = max(shots.get(key, (0, False, band)), (*outcome, band))
    if not shots:
        return {}
    overall = sum(hit for _, hit, _ in shots.values()) / len(shots)
    totals = {}
    for _, hit, band in shots.values():
        sample = totals.setdefault(band, [0, 0])
        sample[0] += hit
        sample[1] += 1
    return {band: round((hits + 5 * overall) / (count + 5) - overall, 4)
            for band, (hits, count) in totals.items() if count >= 3}


def plan_segments(route,spec,client,store=None):
    seed = None
    anchor = None
    if spec["kind"]=="address":
        seed = client.metadata(f"{spec['number']} {route.street}, Taman Desa Temiang, 70200 Seremban, Malaysia",50)
        if seed and route.road.distance(route.point(seed)) <= 15:
            anchor = route.point(seed)
        else:
            seed = None
    if anchor is None and spec.get("strategy","landmark")=="landmark" and route.landmarks:
        anchor = min(route.landmarks,key=route.road.distance)
    if anchor is None and route.junctions:
        anchor = route.junctions[0]
    selection = shape(spec["polygon"]) if spec.get("polygon") else None
    selection_frontages = spec["kind"] == "selection" and spec.get("doorFirst") and selection is not None and not spec.get("span")
    mapped = {}
    if selection_frontages and store is not None and spec.get("doorRevision", 0) >= 15 and not spec.get("cold"):
        from survey_households import anchor_targets, household_report
        slots = household_report(store, route, selection)["households"]
        if any(s["countBasis"] for s in slots):
            wanted = anchor_targets(slots)
            if not wanted:
                return []
            by_id = {s["candidateId"]: s for s in slots}
            # Use the stored household outlines, including any manually corrected dividing lines.
            mapped = frontage_aims(route, [{"geometry": s["geometry"], "properties": {"kind": "house", "id": s["candidateId"]}}
                                            for s in slots if s["candidateId"] in wanted])
            mapped = {span: chosen for span, aims in mapped.items() if (chosen := [
                {**a, "slotId": by_id[a["candidateId"]]["slotId"]} for a in aims if a["candidateId"] in wanted])}
            if spec["doorRevision"] >= 17:
                for aims in mapped.values():
                    for aim in aims:
                        slot = by_id[aim["candidateId"]]
                        aim["doorAim"] = slot["point"]
                        leads = slot.get("plateLeads", [])
                        if leads and len({lead["number"] for lead in leads}) == 1:
                            lead = leads[0]
                            # The reader only receives pixels. Reuse the physical sightline to aim the next camera.
                            aim["plateAim"] = lead["point"]
                            aim["platePanos"] = sorted({item["photo"]["pano"] for item in leads})
                        elif slot.get("plaqueTarget"):
                            target = slot["plaqueTarget"]
                            aim.update(plateAim=target["point"], platePanos=[target["pano"]])
            if not mapped:
                return []
    if selection_frontages and not mapped:
        mapped = mapped_selection_aims(route, selection)
    spans = list(mapped) if mapped else [spec["span"]] if spec.get("span") else route.spans(selection)
    def distance(span):
        line = route.road.geoms[span[0]]
        return line.interpolate(max(span[1],min(span[2],line.project(anchor)))).distance(anchor)
    if anchor is not None:
        spans.sort(key=distance)
    history = learned_camera_angles(store, route.street) if store and spec.get("doorRevision", 0) >= 16 and mapped and not spec.get("cold") else {}
    return [{"span":span,**({"frontageAims":mapped[span]} if mapped else {}),**({"viewHistory":history} if history else {}),**({"seed":seed} if seed else {}),
             **({"anchorStation":route.road.geoms[span[0]].project(anchor)} if anchor else {})} for span in spans]


def reuse_pilot(store, route, spec, planned):
    if spec["kind"]!="street" or "span" in spec or spec.get("cold") or route.street not in PILOTS:
        return planned,None
    pilot_spec = street_spec({"street":route.street,"segment":pilots()[route.street]})
    tasks = store.tasks(store.identity(pilot_spec))
    if len(tasks)!=1 or not tasks[0]["result"]:
        return planned,None
    clip = pilot_spec["span"]
    remaining = []
    for task in planned:
        i,a,b = task["span"]
        if i!=clip[0] or b<=clip[1] or a>=clip[2]:
            remaining.append(task)
            continue
        for low,high in ((a,min(b,clip[1])),(max(a,clip[2]),b)):
            if high-low>=.05:
                remaining.append({**task,"span":[i,low,high]})
    return [{"span":clip},*remaining],tasks[0]


def step_street(store, job, owner, spec):
    route = road_for(spec["street"])
    frontages = StreetFrontages(route, spec, saved_rows(Path(store.namespace), spec)) if spec["kind"] == "frontage" else None
    selected = spec.get("range", {}).get("scanScope") if frontages else None
    tasks = store.tasks(job)
    def reserve(kind):
        store.reserve(job,owner,kind)
    client = StreetClient(reserve, cache_size=72) if selected else StreetClient(reserve)
    if not tasks:
        if spec["kind"] != "selection" and not google_ready() and (selected or frontages is None or frontages.targets):
            raise SurveyPause("missing_configuration")
        if spec["kind"]=="address":
            store.check_new_segment(job,owner)
        if selected:
            planned, previous_pilot = [{"span": selected["span"]}], None
        elif frontages is None:
            planned, previous_pilot = reuse_pilot(store,route,spec,plan_segments(route,spec,client,store))
        else:
            known = {span for span, aims in frontages.targets.items() if any(key.startswith("saved/") for _, _, _, key in aims)}
            planned = [{"span": span} for span in sorted(frontages.targets, key=lambda span: (span not in known, span))]
            previous_pilot = None
        with store.write() as db:
            store.guard(db,job,owner)
            db.executemany("INSERT INTO segments(job,seq,span) VALUES(?,?,?)",
                           [(job,i,encode(item)) for i,item in enumerate(planned)])
            if previous_pilot:
                db.execute("UPDATE segments SET work=?,result=? WHERE job=? AND seq=0",
                           (previous_pilot["work"],previous_pilot["result"],job))
        tasks = store.tasks(job)
    parts = [json.loads(t["result"]) for t in tasks if t["result"]]
    door_first = spec.get("doorFirst", False)
    unfinished = [task for task in tasks if not task["result"]]
    first_pass = next((task for task in (unfinished[:1] if frontages else unfinished)
                       if not json.loads(task["work"]).get("firstPassDone")), None) if door_first else None
    pending = first_pass or next(iter(unfinished), None)
    target_found = any(r["number"]==spec.get("number") and r["status"]=="paired" for part in parts for r in part["doors"])
    if pending and not target_found:
        i = pending["seq"]
        plan = json.loads(pending["span"])
        state = json.loads(pending["work"])
        phase = ""
        if spec["kind"] == "selection" and door_first:
            phase = "首轮取景 · " if first_pass else "复拍核对 · "
        def checkpoint(result=None):
            state_shots = len(state.get("shots",{}))
            message = f"{route.street} · {phase}路段 {i+1}/{len(tasks)} · 已查 {state_shots} 个视角"
            store.checkpoint(job,owner,i,state,message,result)
        if (spec["kind"] == "selection" and plan.get("frontageAims") and not spec.get("cold")
                and not state.get("initialized") and spec.get("doorRevision", 0) >= 15):
            # Another overlapping selection may have finished since this segment was planned.
            from survey_households import has_survey_record, household_report
            slots = household_report(store, route, shape(spec["polygon"]))["households"]
            fresh = {s["candidateId"]: s["slotId"] for s in slots if s["countBasis"] and not has_survey_record(s)}
            remaining = [aim for aim in plan["frontageAims"] if aim["candidateId"] in fresh
                         and aim.get("slotId", fresh[aim["candidateId"]]) == fresh[aim["candidateId"]]]
            state["reusedTargets"] = [a["candidateId"] for a in plan["frontageAims"] if a not in remaining]
            plan["frontageAims"] = remaining
            if not remaining:
                checkpoint(segment_report(route, plan["span"], state, [], []))
                store.transition(job, owner, "queued")
                return
        checkpoint()
        if not google_ready():
            raise SurveyPause("missing_configuration")
        if not state.get("initialized"):
            store.check_new_segment(job,owner)
        if selected:
            part = scan_row(route, selected, state, client, reserve, checkpoint, frontages)
        elif door_first:
            if not state.get("initialized"):
                # Adjacent parts sample the same road stations. Reuse their metadata without another request.
                sampled = set(state.get("sampled", []))
                stops = state.setdefault("stops", {})
                for task in tasks:
                    if task["seq"] == i or json.loads(task["span"])["span"][0] != plan["span"][0]:
                        continue
                    previous = json.loads(task["work"])
                    sampled.update(previous.get("sampled", []))
                    stops.update(previous.get("stops", {}))
                state["sampled"] = sorted(sampled)
            part = scan_selection(route, {**spec, **plan}, plan["span"], state, client, reserve, checkpoint,
                                  refine=first_pass is None, frontages=frontages)
        else:
            part = scan_segment(route,{**spec,**plan},plan["span"],state,client,reserve,checkpoint)
        if part is not None and not selected:
            join_adjacent_reads(route,spec,plan["span"],state,tasks,part,client,frontages=frontages)
        checkpoint(part)
        store.transition(job,owner,"queued")
        return
    if (spec.get("kind") == "selection" and spec.get("doorRevision", 0) >= 15 and spec.get("polygon")
            and not spec.get("cold") and any(json.loads(task["work"]).get("shots") for task in tasks)):
        from survey_plate_context import audit_pairs
        audit_pairs(store, route, spec, client, reserve)
    # Serialize cancellation and official writes. Registry retries recognize an already committed job ID.
    with store.write() as db:
        store.guard(db,job,owner)
        if frontages:
            result = frontage_result(store, job, spec, persist=True)
            db.execute("UPDATE jobs SET state='complete',result=?,owner=NULL,lease=NULL,updated=? WHERE id=?",
                       (encode(result),time(),job))
            return
        report = make_report(store,job,route,spec,partial_parts(route,tasks),persist=True)
        report["reviewable"] = spec["kind"]=="street" and not spec.get("cold") and route.street in PILOTS and (
            spec == street_spec({"street":route.street,"segment":pilots()[route.street]})
        )
        result = as_result(spec,report)
        db.execute("UPDATE jobs SET state='complete',result=?,owner=NULL,lease=NULL,updated=? WHERE id=?",
                   (encode(result),time(),job))


def validate_pilots(reports, reviews):
    if len(reports) != len(PILOTS) or any(
        not all(r.get("sidesObserved", {}).get(side) for side in ("1", "-1")) or r["counts"].get("unknownSides") != 0
        for r in reports
    ):
        return "pilot_incomplete"
    if any(survey_conflict(d) for r in reports for d in r["doors"]):
        return "pilot_conflict"
    new = [(r["jobId"],d["addressId"]) for r in reports for d in r["doors"] if d["status"]=="verified"]
    if not new:
        return "pilot_no_new_door"
    checked = [(r["jobId"],d["addressId"]) for r in reports for d in r["doors"]
               if d["status"]=="verified" or d["status"]=="reused" and d.get("evidence")]
    if any(reviews.get(k)==0 for k in checked):
        return "pilot_false_positive"
    return "pilot_review_required" if any(reviews.get(k)!=1 for k in checked) else None


def area_children(store, job):
    with closing(store.connect()) as db:
        return list(db.execute("""SELECT j.* FROM segments s JOIN jobs j ON j.id=json_extract(s.span,'$.child')
                                  WHERE s.job=? AND j.namespace=? ORDER BY s.seq""", (job, store.namespace)))


def completed_reports(store, children):
    reports = []
    for child in children:
        if child["state"] == "complete":
            report = json.loads(child["result"])["report"]
            restore_stored_report(store, child, report)
            apply_household_report(store, json.loads(child["spec"]), {"report": report})
            reports.append(report)
    return reports


def area_summaries(reports, previous=()):
    streets = {}
    for report in reports:
        street = report["street"]
        item = summary(report)
        if street in streets:
            pilot, prior = streets[street]
            # Full-street reports include checkpointed pilot frames and doors. Their request ledger is separate.
            usage = dict(prior["usage"])
            for key, amount in item["usage"].items():
                usage[key] = usage.get(key, 0) + amount
            item["usage"] = usage
            created = {d["addressId"] for d in pilot["doors"] if d["status"]=="verified"}
            reused = sum(d["status"]=="reused" and d.get("addressId") in created for d in report["doors"])
            item["counts"] = {**item["counts"],"newVerified":item["counts"]["newVerified"]+reused,
                              "reused":item["counts"]["reused"]-reused}
        streets[street] = report,item
    summaries = {item["id"]: item for item in previous}
    for street, (_, item) in streets.items():
        summaries[street] = {**summaries.get(street, {}), **item}
    return list(summaries.values())


def area_result(job, reports):
    result = json.loads(job["result"]) if job["result"] else {}
    result.update(status="survey_area", reports=area_summaries(reports, result.get("reports", ())))
    return result


def step_area(store, job, owner):
    bounds = pilots()
    pilot_specs = [street_spec({"street":s,"segment":bounds[s]}) for s in PILOTS]
    children = area_children(store, job)
    if not children:
        with store.write() as db:
            store.guard(db,job,owner)
            for i,spec in enumerate(pilot_specs):
                child = store.create_in(db,spec)
                db.execute("INSERT INTO segments(job,seq,span) VALUES(?,?,?)",(job,i,encode({"child":child})))
        store.transition(job,owner,"waiting")
        return
    reports = completed_reports(store, children)
    def finish(state, reason=None):
        store.transition(job, owner, state, reason=reason, result=area_result(store.get(job), reports))
    if any(c["state"]=="paused" for c in children):
        finish("paused", next(c["reason"] for c in children if c["state"]=="paused"))
        return
    if len(reports)!=len(children):
        store.transition(job,owner,"waiting")
        return
    if len(children)==len(PILOTS):
        with closing(store.connect()) as db:
            reviews = {(r[0],r[1]):r[2] for r in db.execute("SELECT job,address,passed FROM reviews")}
        reason = validate_pilots(reports,reviews)
        if reason:
            finish("paused", reason)
            return
        if os.environ.get("ALAMAT_GOOGLE_AREA_ANALYSIS_AUTHORIZED")!="1":
            finish("paused", "area_scope_required")
            return
        with store.write() as db:
            store.guard(db,job,owner)
            # Enqueue one street at a time so a pause or a failed prerequisite stops expansion.
            append_area_street(store,db,job,len(children))
        store.transition(job,owner,"waiting")
        return
    streets = catalog()["streets"]
    if len(children)-len(PILOTS)<len(streets):
        with store.write() as db:
            store.guard(db,job,owner)
            append_area_street(store,db,job,len(children))
        store.transition(job,owner,"waiting")
        return
    finish("complete")


def append_area_street(store,db,job,index):
    street = catalog()["streets"][index-len(PILOTS)]["id"]
    child = store.create_in(db,street_spec({"street":street}))
    db.execute("INSERT INTO segments(job,seq,span) VALUES(?,?,?)",(job,index,encode({"child":child})))
