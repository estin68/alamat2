"""Read and store operator-confirmed entrances for the local map."""

import json
from collections import defaultdict
from datetime import UTC, datetime
from math import hypot
from uuid import uuid4

from shapely.geometry import Point, shape

from address_postcodes import tokens
from address_photo_evidence import accepted_photo_keys, camera_pose, find_uploaded_plate, photo_key, retire_uploaded_plates
from address_resolver import entrance_location_current, matches_pilot_coverage, read_pilot, street_name_owners, valid_number
from alamat_codes import ClaimConflict, code_street_history, registry
from entrance_review import evidence_pin, survey_area

ROUTE = "/api/addresses/verify-entrance"
SAVED_ROUTE = "/api/addresses/saved"
SAVED_ENTRANCE_ROUTE = "/api/addresses/saved-entrance"
MAP_ENTRANCE_MAX_BODY = 48_000
PICK_TOLERANCE_METERS = 3
SAME_DOOR_METERS = 1


def point(entrance):
    return Point(entrance["lng"], entrance["lat"])


def another_door_at(db, address_id, position, *, replace_estimate=None, superseded=None):
    rows = db.execute("SELECT id,verification,number FROM addresses WHERE id<>? AND verification IS NOT NULL", (address_id,))
    for other_id, raw, number in rows:
        checked = json.loads(raw)
        if point(checked["entrance"]).distance(position) * 111_320 <= SAME_DOOR_METERS:
            if replace_estimate is None or not replace_estimate(checked, number):
                return True
            if superseded is not None:
                superseded.append((other_id, raw))
    return False


def facade_fits_entrance(db, address_id, entrance, photographed):
    position = point(photographed)
    return (point(entrance).distance(position) * 111_320 <= SAME_DOOR_METERS
            and not another_door_at(db, address_id, position))


def checked_footprint(value, entrance):
    if not isinstance(value, dict) or set(value) != {"type", "coordinates"}:
        raise ValueError("Invalid building footprint.")
    kind, coordinates = value["type"], value["coordinates"]
    polygons = [coordinates] if kind == "Polygon" else coordinates if kind == "MultiPolygon" else None
    if not isinstance(polygons, (list, tuple)) or not polygons:
        raise ValueError("Invalid building footprint.")
    vertices = 0
    for polygon in polygons:
        if not isinstance(polygon, (list, tuple)) or not polygon:
            raise ValueError("Invalid building footprint.")
        for ring in polygon:
            if not isinstance(ring, (list, tuple)) or len(ring) < 4 or ring[0] != ring[-1]:
                raise ValueError("Invalid building footprint.")
            vertices += len(ring)
            if vertices > 800 or any(
                not isinstance(pair, (list, tuple)) or len(pair) != 2
                or any(type(item) not in (int, float) for item in pair)
                or not (-180 <= pair[0] <= 180 and -90 <= pair[1] <= 90)
                for pair in ring
            ):
                raise ValueError("Invalid building footprint.")
    geometry = shape(value)
    west, south, east, north = geometry.bounds
    if not geometry.is_valid or hypot(east - west, north - south) * 111_320 > 140 or geometry.distance(entrance) * 111_320 > 30:
        raise ValueError("The building footprint does not match this entrance.")
    return geometry


def photo_tables(db):
    return {row[0] for row in db.execute("""
        SELECT name FROM sqlite_master
        WHERE type='table' AND name IN ('uploaded_address_photos', 'address_photo_history')
    """)}


def registered_photo_view(db, checked, keys, address_id, tables):
    facade = checked.get("facade") or {}
    viewpoint = checked.get("viewpoint") or facade.get("viewpoint")
    if viewpoint:
        return viewpoint, None
    photo_id = facade.get("photoId")
    if not tables or (facade and not photo_id):
        return None, None

    postcode, _, _, number = keys[0]
    if "uploaded_address_photos" in tables:
        for key in keys:
            photo_view = db.execute("""
                SELECT json_extract(plate, '$.viewpoint') FROM uploaded_address_photos
                WHERE postcode=? AND locality=? AND street=? AND number=?
                  AND (json_type(plate, '$.addressId') IS NULL OR json_extract(plate, '$.addressId')=?)
                  AND (? IS NULL OR json_extract(plate, '$.photoId')=?)
                  AND json_type(plate, '$.viewpoint') = 'object'
            """, (*key, address_id, photo_id, photo_id)).fetchone()
            if photo_view:
                return json.loads(photo_view[0]), key
        # An upload can keep its owner after a street or locality alias is removed.
        owned = db.execute("""
            SELECT locality, street, json_extract(plate, '$.viewpoint') FROM uploaded_address_photos
            WHERE postcode=? AND number=?
              AND json_extract(plate, '$.addressId')=?
              AND (? IS NULL OR json_extract(plate, '$.photoId')=?)
              AND json_type(plate, '$.viewpoint')='object'
            LIMIT 2
        """, (postcode, number, address_id, photo_id, photo_id)).fetchall()
        if len(owned) == 1:
            locality, street, stored_view = owned[0]
            return json.loads(stored_view), (postcode, locality, street, number)
    if not photo_id or "address_photo_history" not in tables:
        return None, None
    archived = db.execute("""
        SELECT DISTINCT json_extract(plate, '$.viewpoint') FROM address_photo_history
        WHERE postcode=? AND number=? AND photo_id=?
          AND json_extract(plate, '$.addressId')=?
          AND json_type(plate, '$.viewpoint')='object'
        LIMIT 2
    """, (postcode, number, photo_id, address_id)).fetchall()
    return (json.loads(archived[0][0]) if len(archived) == 1 else None), None


def registered_door_evidence(db, checked, pilot, street, number, address_id, *, include_photo=False, tables=None):
    coverage, streets = pilot
    canonical = photo_key(coverage["postcode"], coverage["locality"], street, number)
    entry = next((item for item in streets if item["name"] == street), None)
    if tables is None:
        tables = photo_tables(db)
    aliases = accepted_photo_keys(coverage, streets, entry, number) if entry and tables else ()
    keys = tuple(dict.fromkeys((canonical, *aliases)))
    viewpoint, aligned_key = registered_photo_view(db, checked, keys, address_id, tables)
    result = {"viewpoint": viewpoint} if viewpoint else {}
    if checked.get("surveyProof"):
        result["surveyProof"] = checked["surveyProof"]
    if supports := checked.get("operatorPhotoSupports"):
        result["operatorPhotoSupports"] = [{"jobId": s["surveyProof"]["jobId"], "photoId": s["surveyProof"]["photoId"]}
                                          for s in supports if entrance_location_current(db, s, number)]
    if include_photo:
        facade = checked.get("facade")
        if not facade and "uploaded_address_photos" in tables:
            for key in (aligned_key,) if aligned_key else keys:
                facade = find_uploaded_plate(db, key, address_id=address_id)
                if facade:
                    break
        result["facade"] = facade
    return result


def map_address_records(db, pilot, *, current_only=False, area=None):
    coverage, _ = pilot
    tables = photo_tables(db)
    rows = db.execute("""
        SELECT id, street, number, verification FROM addresses AS a
        WHERE verification IS NOT NULL
          AND NOT EXISTS (
            SELECT 1 FROM addresses AS b WHERE a.street = b.street AND a.number = b.number AND a.id <> b.id
          )
        ORDER BY street COLLATE NOCASE, CAST(number AS INTEGER), number
    """)
    records = []
    footprints = {}
    names = {s["name"]:set(map(tuple,s["names"])) for s in pilot[1]}
    surveyed = {s["name"]:set(map(tuple,s["names"])) for s in survey_area()[1]}
    for row in rows:
        try:
            checked = json.loads(row["verification"])
            entrance = checked["entrance"]
            location = point(entrance)
            if not (-180 <= location.x <= 180 and -90 <= location.y <= 90):
                continue
        except (KeyError, TypeError, ValueError):
            continue
        if area is not None and not area.covers(location):
            continue
        if current_only and not entrance_location_current(db, checked, row["number"]):
            continue
        record = {
            "id": row["id"], "street": row["street"], "houseNumber": row["number"],
            "locality": coverage["locality"], "postcode": coverage["postcode"],
            "entrance": {"lng": location.x, "lat": location.y}, "approachStreet": checked.get("approachStreet"),
        }
        aliases = [name for name,words in surveyed.items() if words & names.get(row["street"],set())]
        if len(aliases)==1 and aliases[0] != row["street"]:
            record["surveyStreet"] = aliases[0]
        record.update(registered_door_evidence(db, checked, pilot, row["street"], row["number"], row["id"], tables=tables))
        footprint = checked.get("footprint")
        if footprint:
            try:
                geometry = checked_footprint(footprint, location)
            except ValueError:
                pass
            else:
                matches_by_geometry = footprints.setdefault(geometry.bounds, [])
                for previous, matches in matches_by_geometry:
                    if previous.equals(geometry):
                        matches.append((record, footprint))
                        break
                else:
                    matches_by_geometry.append((geometry, [(record, footprint)]))
        records.append(record)
    # A single roof can cover multiple confirmed entrances. Leave individual gate labels clickable.
    for group in footprints.values():
        for _, matches in group:
            if len(matches) == 1:
                record, footprint = matches[0]
                record["footprint"] = footprint
    return records


def reviewed_map_plates(db, pilot, entrances):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='view' AND name='confirmed_street_plates'").fetchone():
        return []
    coverage, streets, *_ = survey_area()
    if pilot and not matches_pilot_coverage(pilot[0], coverage):
        return []
    # The photo review imports the survey, which uses this module to store checked entrances.
    from street_review import PAGE_ROUTE as REVIEW_PAGE, has_frame_pitch, has_plate_context, media_folder, review_frontage_locator, review_url

    surveyed_streets = {tokens(street["name"]): street["name"] for street in streets}
    registered_streets = defaultdict(set)
    surveyed_aliases = {}
    for entry in pilot[1] if pilot else ():
        for name in entry["names"]:
            registered_streets[name].add(entry["name"])
        aliases = surveyed_streets.keys() & set(entry["names"])
        if len(aliases) == 1:
            surveyed_aliases[entry["name"]] = surveyed_streets[next(iter(aliases))]
    saved = {(record["street"], record["houseNumber"].upper()): record for record in entrances}
    contexts = {}
    if has_plate_context(db):
        contexts = {(row["batch"], row["frame"]): row["box"] for row in db.execute(
            "SELECT batch, frame, box FROM street_review_plate_context"
        )}
    pitch = "frame.pitch" if has_frame_pitch(db) else "NULL"
    rows = db.execute(f"""
        SELECT c.street, c.house_number, c.literal, c.batch, c.frame, r.camera_lat, r.camera_lng, r.heading, r.fov,
               r.action, {pitch} AS pitch
        FROM confirmed_street_plates c
        JOIN street_review_latest r ON r.batch=c.batch AND r.frame=c.frame
        JOIN street_review_frames frame ON frame.batch=c.batch AND frame.frame=c.frame
        WHERE c.house_number IS NOT NULL
        ORDER BY r.revision DESC
    """)
    evidence = {}
    for row in rows:
        street_key = tokens(row["street"])
        number = row["house_number"].upper()
        matches = registered_streets.get(street_key, ())
        canonical = next(iter(matches)) if len(matches) == 1 else None
        survey_street = None if len(matches) > 1 else surveyed_streets.get(street_key) or surveyed_aliases.get(canonical)
        if not (matches or survey_street) or not valid_number(number.lower()):
            continue
        key = (canonical, () if canonical else street_key, number)
        previous = evidence.get(key)
        if previous and previous[1]:
            continue
        url = f"/alamat/street-review/{row['batch']}/photo/{row['frame']}"
        photo_url = url if REVIEW_PAGE.fullmatch(url) and (media_folder(row["batch"]) / f"{row['frame']}.jpg").is_file() else None
        if previous is None or photo_url:
            evidence[key] = row, photo_url, survey_street

    reviews, locators = [], {}
    for (canonical, street_key, number), (row, photo_url, survey_street) in evidence.items():
        if canonical and (registered := saved.get((canonical, number))) is not None:
            if photo_url:
                registered["plateReview"] = {"plateText": row["literal"], "photoUrl": photo_url}
            continue
        street = canonical or surveyed_streets.get(street_key) or row["street"].strip()
        identity = f"registered:{canonical}" if canonical else f"street:{' '.join(street_key)}"
        record = {"id": f"review:{identity}:{number}", "street": street, "houseNumber": number,
                  "plateText": row["literal"], "postcode": coverage["postcode"], "locality": coverage["locality"]}
        if survey_street and survey_street != street:
            record["surveyStreet"] = survey_street
        if REVIEW_PAGE.fullmatch(f"/alamat/street-review/{row['batch']}/photo/{row['frame']}"):
            record["reviewHref"] = f"{review_url(row['batch'])}#frame-{row['frame']}"
        lng, lat = row["camera_lng"], row["camera_lat"]
        if (survey_street and type(lng) in (int, float) and type(lat) in (int, float)
                and -180 <= lng <= 180 and -90 <= lat <= 90):
            if survey_street not in locators:
                locators[survey_street] = review_frontage_locator(survey_street)
            locator = locators[survey_street]
            box = contexts.get((row["batch"], row["frame"])) if row["action"] == "correct" else None
            try:
                plaque = json.loads(box) if box else None
            except ValueError:
                plaque = None
            if locator and (location := locator({"lng": lng, "lat": lat}, row["heading"], row["fov"], plaque, row["pitch"])):
                record.update(location)
        if photo_url:
            record["photoUrl"] = photo_url
        reviews.append(record)
    return sorted(reviews, key=lambda r: (r["street"].casefold(), int(r["houseNumber"].rstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ")),
                                         r["houseNumber"]))


def list_map_addresses(payload, path, *, area=None):
    if (not isinstance(payload, dict) or payload.keys() - {"includeReviewed"}
            or type(payload.get("includeReviewed", False)) is not bool):
        raise ValueError("Invalid saved-address request.")
    result = {"records": []}
    if payload.get("includeReviewed"):
        result["reviewedPlates"] = []
    pilot = None
    if path.is_file():
        with registry(path) as db:
            pilot = read_pilot(db)
            if pilot:
                result["records"] = map_address_records(db, pilot, current_only=True, area=area)
            if "reviewedPlates" in result:
                result["reviewedPlates"] = reviewed_map_plates(db, pilot, result["records"])
    if "reviewedPlates" in result:
        from google_survey_jobs import operator_reviewed_plates
        coverage = survey_area()[0]
        if not pilot or matches_pilot_coverage(pilot[0], coverage):
            result["reviewedPlates"].extend(operator_reviewed_plates(path, result["records"], coverage))
    return result


def registry_in_area(evidence, area):
    if area is None:
        return evidence

    def inside(position):
        return position is not None and area.covers(point(position))

    return {"registeredEntrances": [r for r in evidence["registeredEntrances"] if inside(r["entrance"])],
            "reviewedPlates": [r for r in evidence["reviewedPlates"]
                               if inside(r.get("frontageEstimate", {}).get("point"))
                               or r.get("selectionGeometry") and area.covers(shape(r["selectionGeometry"]))
                               or r.get("photoSightline") and area.intersects(shape(r["photoSightline"]))]}


def street_registry_evidence(path, street, area=None):
    saved = list_map_addresses({"includeReviewed": True}, path)

    def same_street(record):
        return record.get("surveyStreet", record["street"]) == street

    return registry_in_area({
        "registeredEntrances": [r for r in saved["records"] if same_street(r)],
        "reviewedPlates": [r for r in saved["reviewedPlates"] if same_street(r)],
    }, area)


def saved_map_entrance(payload, path):
    if set(payload) != {"addressId"} or not isinstance(payload["addressId"], str) or not 1 <= len(payload["addressId"]) <= 100:
        raise ValueError("Invalid address ID.")
    if path.is_file():
        with registry(path) as db:
            pilot = read_pilot(db)
            row = db.execute("""
                SELECT street, number, verification FROM addresses AS a
                WHERE id=? AND verification IS NOT NULL AND NOT EXISTS (
                    SELECT 1 FROM addresses AS b WHERE a.street=b.street AND a.number=b.number AND a.id<>b.id
                )
            """, (payload["addressId"],)).fetchone()
            if pilot and row:
                checked = json.loads(row["verification"])
                if not entrance_location_current(db, checked, row["number"]):
                    return {"status": "unavailable"}
                evidence = registered_door_evidence(
                    db, checked, pilot, row["street"], row["number"], payload["addressId"], include_photo=True,
                )
                return {"status": "saved", "approachStreet": checked["approachStreet"], **evidence}
    return {"status": "unavailable"}


def estimated_photo_proof(checked):
    proof = checked.get("surveyProof") or {}
    if proof.get("method") == "operator_photo_feedback" and proof.get("locationMethod") == "plate_ray_to_satellite_cell":
        return proof
    return {}


def different_photo_cameras(first, second):
    def plate(proof):
        frames = proof.get("evidence") or []
        return (frames[0].get("plate") or {}) if frames else {}
    a, b = plate(first), plate(second)
    x, y = (item.get("pose") or {} for item in (a, b))
    return bool(a.get("digest") and b.get("digest") and a["digest"] != b["digest"]
                and x.get("pano") and y.get("pano") and x["pano"] != y["pano"]
                and x.get("point") and y.get("point") and point(x["point"]).distance(point(y["point"])) * 111_320 >= 3)


def revoke_photo_review_entrance(path, job, photo):
    """Withdraw only a pin created from this exact photo review, retaining its address history."""
    if not path.is_file():
        return 0
    def matches(proof):
        return (proof.get("jobId"), proof.get("photoId")) == (job, photo)

    with registry(path, write=True) as db:
        rows = db.execute("""SELECT id,number,verification FROM addresses
            WHERE json_extract(verification,'$.surveyProof.method')='operator_photo_feedback'
              AND ((json_extract(verification,'$.surveyProof.jobId')=? AND json_extract(verification,'$.surveyProof.photoId')=?)
                OR EXISTS (SELECT 1 FROM json_each(verification,'$.operatorPhotoSupports') s
                           WHERE json_extract(s.value,'$.surveyProof.jobId')=? AND json_extract(s.value,'$.surveyProof.photoId')=?))""",
                          (job, photo, job, photo)).fetchall()
        withdrawn = 0
        for address_id, number, raw in rows:
            checked = json.loads(raw)
            supports = [s for s in checked.pop("operatorPhotoSupports", []) if not matches(s["surveyProof"])]
            if matches(checked["surveyProof"]):
                replacement = next((s for s in supports if entrance_location_current(path, s, number)
                                    and not another_door_at(db, address_id, point(s["entrance"]))), None)
                if replacement:
                    checked.update(replacement)
                    supports.remove(replacement)
                else:
                    checked, withdrawn = None, withdrawn + 1
            if checked is not None and supports:
                checked["operatorPhotoSupports"] = supports
            db.execute("UPDATE addresses SET verification=? WHERE id=? AND verification=?",
                       (json.dumps(checked) if checked else None, address_id, raw))
    return withdrawn


def save_map_entrance(payload, path, *, facade=None, boundary=None, survey_proof=None):
    required = {"street", "houseNumber", "entrance"}
    if not isinstance(payload, dict) or not required <= payload.keys() <= required | {"addressId", "footprint", "viewpoint"}:
        raise ValueError("Invalid map entrance.")
    street, number, reviewed_id = payload["street"], payload["houseNumber"], payload.get("addressId")
    if not isinstance(street, str) or not isinstance(number, str) or not valid_number(number.lower()):
        raise ValueError("Invalid street or house number.")
    if reviewed_id is not None and (not isinstance(reviewed_id, str) or not reviewed_id or len(reviewed_id) > 100):
        raise ValueError("Invalid address ID.")
    number = number.upper()
    coverage, surveyed_streets, *_ = survey_area()
    matching_survey = [item for item in surveyed_streets if tokens(street) in item["names"]]
    if not matching_survey:
        return {"status": "outside_survey"}
    if len(matching_survey) != 1:
        raise ClaimConflict("The survey includes multiple streets with the same name. Review the street first.")
    surveyed_street, = matching_survey
    entrance = evidence_pin(surveyed_street["name"], payload["entrance"])
    if boundary is not None and not boundary.covers(point(entrance)):
        return {"status": "outside_boundary"}
    footprint = payload.get("footprint")
    viewpoint = payload.get("viewpoint")
    if survey_proof is not None and viewpoint is None:
        raise ValueError("The survey evidence is missing a camera angle.")
    if viewpoint is not None:
        # Look up the panorama by the reviewed camera position when reopening a record.
        pose = camera_pose(viewpoint)
        viewpoint = {key: pose[key] for key in ("point", "heading", "pitch", "zoom")}

    replacement_ok = None
    def replace_stale_estimate(checked, old_number):
        nonlocal replacement_ok
        old_proof = estimated_photo_proof(checked)
        if not (survey_proof and old_proof) or entrance_location_current(path, checked, old_number):
            return False
        incoming = {"entrance": entrance, "surveyProof": survey_proof}
        if estimated_photo_proof(incoming) and not different_photo_cameras(old_proof, survey_proof):
            return False
        if replacement_ok is None:
            if estimated_photo_proof(incoming):
                replacement_ok = entrance_location_current(path, incoming, number)
            else:
                from google_survey_jobs import independent_replacement_location
                replacement_ok = independent_replacement_location(path, surveyed_street["name"], number, entrance, survey_proof)
        return replacement_ok
    with registry(path, write=True) as db:
        pilot = read_pilot(db)
        streets = list(pilot[1]) if pilot else list(surveyed_streets)
        if pilot and not matches_pilot_coverage(pilot[0], coverage):
            raise ClaimConflict("This address registry is for another pilot area. This entrance cannot be saved here.")
        matching_streets = [item for item in streets if tokens(surveyed_street["name"]) in item["names"]]
        if len(matching_streets) > 1:
            raise ClaimConflict("Multiple streets in the registry have the same name. Review the street first.")
        registered_street = matching_streets[0]["name"] if matching_streets else surveyed_street["name"]
        if not matching_streets:
            streets.append(surveyed_street)
        if not pilot or not matching_streets:
            db.execute("INSERT OR REPLACE INTO pilot VALUES (1, ?, ?)",
                       (json.dumps(pilot[0] if pilot else coverage), json.dumps(streets)))

        street_tokens = tokens(registered_street)
        owners = street_name_owners(streets)
        history = code_street_history(db, number)
        ids = set()
        for address_id, name, current in db.execute("""
            SELECT id, street, 1 FROM addresses WHERE number = ?
            UNION ALL SELECT c.address_id, c.street, 0 FROM alamat_codes c WHERE c.number = ?
                AND NOT EXISTS (SELECT 1 FROM addresses a WHERE a.id = c.address_id)
        """, (number, number)):
            label = tokens(name)
            matches = owners.get(label, ())
            # Active rows store the registered street, even when a different street uses it as an alias.
            if current and label in matches:
                matches = (label,)
            if not current and not (label == street_tokens and matches == {label}):
                matches = set(matches).union(candidate for alias in history.get(address_id, ())
                                             for candidate in owners.get(tokens(alias), ()))
            if street_tokens in matches:
                if len(matches) != 1:
                    raise ClaimConflict("The street for this registered number is ambiguous. Review it first.")
                ids.add(address_id)
        if len(ids) > 1:
            raise ClaimConflict("The address has a conflicting record. Review it first.")
        address_id = ids.pop() if ids else uuid4().hex
        if reviewed_id is not None and reviewed_id != address_id:
            raise ClaimConflict("The number differs from the saved address. Select the correct address.")
        row = db.execute("SELECT verification FROM addresses WHERE id=?", (address_id,)).fetchone()
        old = json.loads(row[0]) if row and row[0] else None
        displaced = old if old and replace_stale_estimate(old, number) else None
        if displaced:
            old = None
        if facade and old:
            if boundary is not None and not boundary.covers(point(old["entrance"])):
                return {"status": "outside_boundary"}
            if not facade_fits_entrance(db, address_id, old["entrance"], payload["entrance"]):
                raise ClaimConflict("The photo location differs from the verified entrance.")
            if not old.get("facade") or facade.get("appearance") and not old["facade"].get("appearance"):
                db.execute("UPDATE addresses SET verification=? WHERE id=?", (json.dumps({**old, "facade": facade}), address_id))
            return {"status": "saved", "addressId": address_id, "entrance": old["entrance"], "postcode": coverage["postcode"]}
        # Imported field surveys can be more precise than the map pin form.
        if old and entrance == {key: round(value, 6) for key, value in old["entrance"].items()}:
            entrance = old["entrance"]
        position = point(entrance)
        gap = point(old["entrance"]).distance(position) * 111_320 if old else 0
        if survey_proof and old:
            current_estimate = estimated_photo_proof(old)
            if current_estimate and not entrance_location_current(path, old, number):
                raise ClaimConflict("Independent evidence is needed to locate the home in the earlier photo.")
            if gap > 2:
                raise ClaimConflict("The location in the new evidence is more than two meters from the saved entrance.")
            # A retried commit can recognize its own write without moving a previously checked pin.
            created_by_job = old.get("surveyProof", {}).get("jobId") == survey_proof["jobId"]
            replace_photo_review = (old.get("surveyProof", {}).get("method") == "operator_photo_feedback"
                                    and survey_proof.get("method") == "google_independent_views")
            if replace_photo_review or (survey_proof.get("method") != "operator_photo_feedback"
                                        and survey_proof.get("candidateId") and survey_proof.get("evidence")
                                        and not old.get("surveyProof", {}).get("evidence")):
                # Supplement the proof without changing a manually checked entrance or outline.
                old.update(surveyProof=survey_proof, viewpoint=viewpoint)
                if replace_photo_review:
                    old.pop("operatorPhotoSupports", None)
                    old.update(recordedVia="dual_view")
                    old["evidence"] = {**old.get("evidence", {}), "source": "google_street_survey"}
                db.execute("UPDATE addresses SET verification=? WHERE id=?", (json.dumps(old), address_id))
            attached_photo = (current_estimate.get("jobId"), current_estimate.get("photoId")) == (
                survey_proof.get("jobId"), survey_proof.get("photoId"))
            if (current_estimate and survey_proof.get("method") == "operator_photo_feedback"
                    and survey_proof.get("candidateId") == current_estimate.get("candidateId")
                    and different_photo_cameras(current_estimate, survey_proof)):
                support = {"surveyProof": survey_proof, "entrance": entrance, "viewpoint": pose}
                if entrance_location_current(path, support, number):
                    supports = old.setdefault("operatorPhotoSupports", [])
                    if support not in supports:
                        supports.append(support)
                        db.execute("UPDATE addresses SET verification=? WHERE id=?", (json.dumps(old), address_id))
                    attached_photo = True
            return {"status": "saved", "addressId": address_id, "entrance": old["entrance"],
                    "surveyNew": created_by_job, "viewpoint": old.get("viewpoint"), "photoAttached": attached_photo}
        if reviewed_id is None and gap > PICK_TOLERANCE_METERS:
            raise ClaimConflict("A different location is already verified for this number. Review the registry first.")
        superseded = []
        if another_door_at(db, address_id, position, replace_estimate=replace_stale_estimate if survey_proof else None,
                           superseded=superseded):
            raise ClaimConflict("This entrance is registered to another home. Check the number and location.")
        if footprint is not None:
            try:
                checked_footprint(footprint, position)
            except ValueError:
                footprint = None
        if footprint is None and reviewed_id == address_id and old and old.get("footprint"):
            saved_roof = old["footprint"]
            try:
                if checked_footprint(saved_roof, position).covers(position):
                    footprint = saved_roof
            except ValueError:
                pass
        same_entrance = gap <= SAME_DOOR_METERS and (
            not displaced or point(displaced["entrance"]).distance(position) * 111_320 <= SAME_DOOR_METERS)
        unchanged = old and entrance == old["entrance"]
        checked = {
            **(old or {}), "entrance": entrance, "recordedVia": "map_review",
            "approachStreet": old["approachStreet"] if old and same_entrance else surveyed_street["name"],
            "evidence": old["evidence"] if unchanged else {
                "source": "reviewed_imagery", "checkedAt": datetime.now(UTC).isoformat(timespec="seconds"),
            },
        }
        identity = photo_key(coverage["postcode"], coverage["locality"], surveyed_street["name"], number)
        if facade and not old:
            checked["recordedVia"] = "dual_view"
            checked["facade"] = facade
        elif not same_entrance:
            checked.pop("facade", None)
            checked.pop("entranceMedia", None)
            street_entry = matching_streets[0] if matching_streets else surveyed_street
            retire_uploaded_plates(db, address_id, pilot[0] if pilot else coverage, streets, street_entry, number)
        if same_entrance and not checked.get("facade"):
            attached = find_uploaded_plate(db, identity, address_id=address_id)
            if attached and attached.get("permission") in ("owned", "licensed"):
                if "addressId" not in attached:
                    attached["addressId"] = address_id
                    db.execute("""
                        UPDATE uploaded_address_photos SET plate=?
                         WHERE postcode=? AND locality=? AND street=? AND number=?
                    """, (json.dumps(attached, ensure_ascii=False), *identity))
                checked["facade"] = attached
        if footprint is not None:
            checked["footprint"] = footprint
        elif not same_entrance:
            checked.pop("footprint", None)
        if viewpoint is not None:
            checked["viewpoint"] = viewpoint
        elif not same_entrance:
            checked.pop("viewpoint", None)
        if survey_proof:
            photo_review = survey_proof.get("method") == "operator_photo_feedback"
            checked.update(recordedVia="map_review" if photo_review else "dual_view",
                           surveyProof=survey_proof, viewpoint=pose)
            checked["evidence"]["source"] = "reviewed_imagery" if photo_review else "google_street_survey"
        elif old and (not unchanged or estimated_photo_proof(old)):
            checked.pop("surveyProof", None)
            checked.pop("operatorPhotoSupports", None)
        db.execute("""
            INSERT INTO addresses (id, street, number, verification) VALUES (?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET street = excluded.street, verification = excluded.verification
        """, (address_id, registered_street, number, json.dumps(checked)))
        db.executemany("UPDATE addresses SET verification=NULL WHERE id=? AND verification=?", superseded)
        result = {"status": "saved", "addressId": address_id, "entrance": entrance, "postcode": coverage["postcode"]}
        if survey_proof:
            result["surveyNew"] = True
        if facade is None:
            result.update(approachStreet=checked["approachStreet"], facade=checked.get("facade"),
                          viewpoint=checked.get("viewpoint"))
            if "footprint" in checked:
                record = next(item for item in map_address_records(db, (pilot[0] if pilot else coverage, streets))
                              if item["id"] == address_id)
                if "footprint" in record:
                    result["footprint"] = record["footprint"]
    return result
