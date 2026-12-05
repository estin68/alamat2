"""Read saved survey outcomes and share Google Street View camera links."""

from functools import cache
from math import isfinite
from pathlib import Path

from google_survey_jobs import captured_photo_id, checkpoint_photos, survey_evidence_db
from house_survey import selected_area
from house_survey_demo import demo_enabled
from house_survey_google import SurveyError, compare_literal, plate_literal
from house_survey_preview import archived_confirmed_plate, archived_households, drawn_outlines, saved_outlines
from house_survey_recheck import check_photo, operator_photo, street_photo, target_check
from house_survey_replay_candidates import recovered_replay_candidates
from house_survey_report import google_view
from house_survey_store import parsed


VIEW_LABELS = {"wide": "Wide view", "wide_retry": "Follow-up view", "detail": "Close-up view",
               "door": "Front door view", "gate": "Gate view"}
OUTCOMES = {"unreadable": "unreadable", "entrance_unseen": "entrance_unseen", "unassigned": "unassigned"}
NOTES = {"no_coverage": "The archived survey found no usable Street View coverage.", "streetview_missing": "The archived record marks Street View as unavailable.",
         "service_failed": "The archived survey produced no reading."}


def saved_views(db, namespace, records):
    references = {}
    for record in records:
        for item in [*record.get("attempts", []), *record.get("photos", [])]:
            if item.get("jobId") and item.get("photoId"):
                references.setdefault(item["jobId"], set()).add(item["photoId"])
    if not references or db is None:
        return {}
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"jobs", "segments"}.issubset(tables):
        return {}
    cameras = {}
    for (job,) in db.execute("SELECT id FROM jobs WHERE namespace=?", (namespace,)):
        if job not in references:
            continue
        photos = references[job]
        for key, shot in checkpoint_photos(db, job):
            digest = (shot.get("read") or {}).get("digest")
            if not digest or not shot.get("pose"):
                continue
            photo = captured_photo_id(job, key, digest)
            if photo in photos:
                cameras[job, photo] = shot["pose"]
        if "survey_photo_retakes" in tables:
            for photo, pose in db.execute("SELECT id, pose FROM survey_photo_retakes WHERE job=?", (job,)):
                if photo in photos:
                    cameras.setdefault((job, photo), parsed(pose))
    return cameras


def view_url(pose):
    if not isinstance(pose, dict) or not pose.get("pano") or not isinstance(pose.get("point"), dict):
        return None
    numbers = [*(pose.get(key) for key in ("heading", "pitch", "fov")),
               *(pose["point"].get(key) for key in ("lat", "lng"))]
    return google_view(pose) if all(isinstance(value, (int, float)) and isfinite(value) for value in numbers) else None


@cache
def recollected_views():
    path = Path(__file__).with_name("data") / "temiang-view-recollection.json"
    return parsed(path.read_text(encoding="utf-8"))


def capture_review(record):
    if not (collection := recollected_views().get(record["slotId"])) or collection["street"] != record.get("street"):
        return None
    return {"note": collection["note"], "literal": plate_literal(collection.get("literal")),
            "views": [{"label": pose["label"], "url": url, "date": pose["date"]}
                      for pose in collection["views"] if (url := view_url(pose))]}


def replay_house(home, record, cameras, review=None, candidate=None, recheck=None):
    result = {"id": home["id"], "order": home["order"], "state": "no_record", "literal": None,
              "views": [], "reviewable": record is not None, "confirmedPlate": archived_confirmed_plate(record, review)}
    if review is not None:
        result["review"] = review
    if recheck is not None:
        result["recheck"] = recheck
    if record is None:
        return result
    if captured := capture_review(record):
        result["captureReview"] = captured
    attempts = record.get("attempts", [])
    retained_photos = record.get("photos", [])
    if literal := archived_confirmed_plate(record):
        result.update(state="confirmed", literal=literal)
    elif record.get("status") == "conflict":
        result.update(state="unassigned", note="The archived number readings conflict.")
    else:
        visibility = record.get("visibility")
        result["state"] = OUTCOMES.get(visibility, "no_record")
        if visibility in NOTES:
            result["note"] = NOTES[visibility]
        if result["state"] == "unassigned":
            readings = {compare_literal(literal): literal for attempt in attempts for raw in attempt.get("readings", [])
                        if (literal := plate_literal(raw))}
            if len(readings) == 1:
                result["literal"] = next(iter(readings.values()))
    seen = set()
    if candidate and (url := view_url(candidate["pose"])):
        result["additionalCandidate"] = {"literal": candidate["literal"]}
        result["views"].append({"label": "Possible number view", "url": url, "date": candidate["pose"].get("date")})
        seen.add(url)
    for item in [*retained_photos, *attempts]:
        pose = cameras.get((item.get("jobId"), item.get("photoId")))
        url = view_url(pose)
        if not url or url in seen:
            continue
        seen.add(url)
        role = item.get("role") or item.get("viewRole")
        result["views"].append({"label": VIEW_LABELS.get(role, "Street View"), "url": url, "date": pose.get("date")})
    return result


def replay_area(body):
    if not demo_enabled():
        raise SurveyError("demo_unavailable", "This route serves archived Street View records in demo mode.", 409)
    if body.get("source", "google") != "google":
        raise SurveyError("unknown_source", "Surveys use Google Maps and Google Street View.", 400)
    return selected_area(body)


def replay_houses(db, area, start, namespace, records=None):
    if records is None:
        records = archived_households(db, namespace)
    homes = saved_outlines(area, start, namespace, records=records)["houses"]
    displayed = {home["id"] for home in homes}
    matched = {f"saved-{record['slotId']}": record for record in records if f"saved-{record.get('slotId')}" in displayed}
    return homes, matched


def outline_replay(body, namespace, get_store):
    area, start = replay_area(body)
    if body.get("dividers"):
        homes = drawn_outlines(area, start, body["dividers"])["houses"]
        return {"source": "archive_replay", "houses": [replay_house(home, None, {}) for home in homes]}
    with survey_evidence_db() as db:
        homes, matched = replay_houses(db, area, start, namespace)
        cameras = saved_views(db, namespace, matched.values())
        candidates = recovered_replay_candidates(db, namespace, matched)
    slots = {identity: record["slotId"] for identity, record in matched.items()}
    store = get_store() if slots else None
    reviews = store.replay_reviews(namespace, slots.values()) if store else {}
    rechecks = store.replay_rechecks(namespace, slots.values()) if store else {}
    return {"source": "archive_replay", "houses": [replay_house(home, matched.get(home["id"]), cameras,
                                                               reviews.get(slots.get(home["id"])), candidates.get(home["id"]),
                                                               rechecks.get(slots.get(home["id"])))
                                                  for home in homes]}


def replay_house_id(body):
    house = body.get("houseId")
    if body.get("dividers") or not isinstance(house, str) or not house.startswith("saved-"):
        raise SurveyError("invalid_replay_house", "Choose a home with an archived record in this area.", 422)
    return house


def input_literal(raw):
    literal = plate_literal(raw)
    if raw is not None and (not isinstance(raw, str) or (raw.strip() and not literal)):
        raise SurveyError("invalid_review", "Enter a valid house number.", 422)
    return literal


def input_note(note):
    if not isinstance(note, str) or len(note) > 500:
        raise SurveyError("invalid_review", "Review notes can contain up to 500 characters.", 400)
    return note.strip()


def save_outline_review(body, namespace, get_store):
    area, start = replay_area(body)
    house = replay_house_id(body)
    status = body.get("status")
    if status not in ("confirmed", "issue"):
        raise SurveyError("invalid_review", "Select a valid review result.", 400)
    note = input_note(body.get("note", ""))
    if status == "issue" and not note:
        raise SurveyError("invalid_review", "Describe the issue you found.", 422)
    literal = input_literal(body.get("literal"))
    with survey_evidence_db() as db:
        _, matched = replay_houses(db, area, start, namespace)
    record = matched.get(house)
    if record is None:
        raise SurveyError("unknown_house", "No archived record was found for this home in the survey area.", 404)
    review = get_store().save_replay_review(namespace, record["slotId"], {"status": status, "literal": literal, "note": note})
    return {"review": review, "confirmedPlate": archived_confirmed_plate(record, review)}


def recheck_pose(db, namespace, house, record):
    if capture_review(record):
        # The corrected review frames supersede the displaced legacy crop.
        return None
    if candidate := recovered_replay_candidates(db, namespace, {house: record}).get(house):
        if view_url(candidate["pose"]):
            return candidate["pose"]
    cameras = saved_views(db, namespace, [record])
    for item in [*record.get("photos", []), *record.get("attempts", [])]:
        pose = cameras.get((item.get("jobId"), item.get("photoId")))
        if view_url(pose):
            return pose
    return None


def submit_outline_recheck(body, namespace, get_store):
    area, start = replay_area(body)
    house = replay_house_id(body)
    uploaded = body.get("image") is not None
    with survey_evidence_db() as db:
        records = archived_households(db, namespace)
        _, matched = replay_houses(db, area, start, namespace, records)
        record = matched.get(house)
        if record is None:
            raise SurveyError("unknown_house", "No archived record was found for this home in the survey area.", 404)
        pose = None if uploaded else recheck_pose(db, namespace, house, record)

    store = get_store()
    slot = record["slotId"]
    review = store.replay_reviews(namespace, [slot]).get(slot, {})
    previous = store.replay_rechecks(namespace, [slot]).get(slot, {})
    hint = input_literal(body.get("literal", review.get("literal") or previous.get("hint")))
    note = input_note(body.get("note", review.get("note") or previous.get("hintNote") or ""))
    belongs = target_check(area, records, slot, pose) if pose else None
    source = "photo" if uploaded else "streetview"
    with (operator_photo(body["image"]) if uploaded else street_photo(pose)) as photo:
        state, literal, evidence, bounds = check_photo(photo, hint, note, belongs=belongs)
        digest = photo.info["image_sha256"]
    result = {"state": state, "literal": literal, "hint": hint, "hintNote": note, "evidence": evidence,
              "source": source, "box": bounds, "imageSha256": digest}
    return {"recheck": store.save_replay_recheck(namespace, slot, result)}
