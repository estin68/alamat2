"""Publish operator-verified entrances through the existing pilot address registry."""

import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from uuid import uuid4

from shapely.geometry import shape

from address_postcodes import tokens
from address_resolver import entrance_location_current, read_pilot, registry_path
from alamat_codes import registry
from house_survey_geometry import SurveyGeometry, position
from house_survey_store import database_path
from local_house_ocr import parse_street_plate


METHOD = "household_survey_review"


def canonical_number(review, street):
    try:
        number, _ = parse_street_plate(review["literal"], street)
        return number
    except (ValueError, TypeError, AttributeError):
        return None


def publish(store, run, house, review, review_id):
    # The formatted address in the delivery registry must belong to its existing pilot.
    try:
        with registry(registry_path(), write=True) as db:
            pilot = read_pilot(db)
            if pilot is None or review["postcode"] != pilot[0]["postcode"]:
                return {"status": "outside_registry"}
            matches = [street["name"] for street in pilot[1] if tokens(review["street"]) in street["names"]]
            if len(matches) != 1:
                return {"status": "unknown_street"}
            street, = matches
            number = canonical_number(review, street)
            if not number:
                return {"status": "unsupported_number"}
            requested_point = position(review["point"])
            from entrance_review import survey_area
            pilot_bounds, _, _, _, boundary = survey_area()
            if pilot[0]["postcode"] == pilot_bounds["postcode"] and not boundary.covers(requested_point):
                return {"status": "outside_registry"}

            shot = next(photo for photo in house["shots"] if photo["attempt"] == review["attempt"])
            if store.photo(run["id"], shot["filename"], digest=shot["sha256"]) is None:
                return {"status": "missing_evidence"}
            if review.get("locationAttempt"):
                location = next(photo for photo in house["shots"] if photo["attempt"] == review["locationAttempt"])
                if not store.photo(run["id"], location["filename"], digest=location["sha256"]):
                    return {"status": "missing_evidence"}
            addresses = db.execute("SELECT id,verification FROM addresses WHERE street=? AND number=?", (street, number)).fetchall()
            if len(addresses) > 1:
                return {"status": "conflict"}
            id_for_code = db.execute("SELECT address_id FROM alamat_codes WHERE street=? AND number=?", (street, number)).fetchall()
            if len(id_for_code) > 1 or (addresses and id_for_code and addresses[0]["id"] != id_for_code[0]["address_id"]):
                return {"status": "conflict"}
            current = addresses[0] if addresses else None
            proof = {"method": METHOD, "jobId": run["id"], "houseId": house["id"], "reviewId": review_id,
                     "attempt": shot["attempt"], "digest": shot["sha256"]}
            if current and current["verification"]:
                checked = json.loads(current["verification"])
                prior = checked.get("surveyProof") or {}
                if (prior.get("method"), prior.get("jobId"), prior.get("houseId")) != (METHOD, run["id"], house["id"]):
                    geo = SurveyGeometry(shape(run["selection"]))
                    if (entrance_location_current(db, checked, number)
                            and geo.local_point(checked["entrance"]).distance(geo.local(requested_point)) <= 2):
                        return {"status": "already_verified", "addressId": current["id"]}
                    return {"status": "conflict"}
            from map_address_registry import another_door_at
            address_id = current["id"] if current else id_for_code[0]["address_id"] if id_for_code else uuid4().hex
            def superseded(old, old_number):
                previous = old.get("surveyProof") or {}
                return ((previous.get("method"), previous.get("jobId"), previous.get("houseId"))
                        == (METHOD, run["id"], house["id"]) and not current_proof(old, old_number))
            if another_door_at(db, address_id, requested_point, replace_estimate=superseded):
                return {"status": "conflict"}
            verified = {"entrance": review["point"], "approachStreet": street, "footprint": house["geometry"],
                        "evidence": {"source": "reviewed_imagery", "checkedAt": datetime.now(timezone.utc).isoformat(timespec="seconds")},
                        "recordedVia": "map_review", "surveyProof": proof}
            db.execute("""INSERT INTO addresses (id,street,number,verification) VALUES (?,?,?,?)
                          ON CONFLICT(id) DO UPDATE SET verification=excluded.verification""",
                       (address_id, street, number, json.dumps(verified, ensure_ascii=False)))
            return {"status": "published", "addressId": address_id}
    except sqlite3.Error:
        return {"status": "registry_unavailable"}


def current_proof(checked, number):
    proof = checked["surveyProof"]
    if not re.fullmatch(r"hs-[0-9a-f]{32}", proof.get("jobId", "")):
        return False
    try:
        with closing(sqlite3.connect(database_path().resolve().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("""
                SELECT r.id,r.record,p.digest FROM survey_reviews r JOIN survey_runs j ON j.id=r.run
                JOIN survey_shots p ON p.run=r.run AND p.house=r.house AND p.seq=?
                WHERE j.source='google' AND j.state='completed' AND r.run=? AND r.house=? ORDER BY r.id DESC LIMIT 1
                """, (proof.get("attempt"), proof.get("jobId"), proof.get("houseId"))).fetchone()
            if not row or row[0] != proof.get("reviewId") or row[2] != proof.get("digest"):
                return False
            review = json.loads(row[1])
            return (review.get("action") in ("correct", "corrected", "located") and review.get("point") == checked.get("entrance")
                    and canonical_number(review, checked["approachStreet"]) == number)
    except (sqlite3.Error, ValueError, KeyError, TypeError):
        return False
