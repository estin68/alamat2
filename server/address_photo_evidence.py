"""Keep uploaded house-number evidence separate from verified entrances."""
import hashlib
import json
import re
import sqlite3
from collections import Counter
from datetime import UTC, datetime
from itertools import product
from math import isfinite
from contextlib import closing

from address_postcodes import tokens
from address_resolver import entrance_location_current, matches_pilot_coverage, read_pilot
from alamat_codes import registry
from facade_transcription import blind_transcribe
from house_number_vision import jpeg_data
from local_house_ocr import parse_street_plate

ROUTE = "/api/addresses/address-photo"
VIEW_ROUTE = "/api/addresses/address-photo-view"
TABLE = """
CREATE TABLE IF NOT EXISTS uploaded_address_photos (
    postcode TEXT, locality TEXT, street TEXT, number TEXT, plate TEXT NOT NULL,
    PRIMARY KEY (postcode, locality, street, number)
)
"""
LOOKUP = """
SELECT plate FROM uploaded_address_photos WHERE postcode=? AND locality=? AND street=? AND number=?
"""
HISTORY = """
CREATE TABLE IF NOT EXISTS address_photo_history (
    postcode TEXT, locality TEXT, street TEXT, number TEXT, photo_id TEXT, plate TEXT NOT NULL,
    PRIMARY KEY (postcode, locality, street, number, photo_id)
)
"""
ARCHIVED_HASHES = """
CREATE TABLE IF NOT EXISTS archived_address_photo_hashes (
    address_id TEXT NOT NULL, photo_id TEXT NOT NULL,
    PRIMARY KEY (address_id, photo_id)
)
"""


def photo_key(postcode, locality, street, number):
    return postcode, " ".join(tokens(locality)), " ".join(tokens(street)), number


def uploaded_plate(path, postcode, locality, street, number):
    if not number or not path.is_file():
        return None
    scope = {"postcode": postcode, "locality": locality, "street": street, "houseNumber": number}
    identity = photo_key(postcode, locality, street, number)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        (address_id, _), _ = upload_scope(db, scope, identity)
        return find_uploaded_plate(db, identity, address_id=address_id)


def find_uploaded_plate(db, identity, *, address_id):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='uploaded_address_photos'").fetchone():
        return None
    row = db.execute(LOOKUP, identity).fetchone()
    plate = json.loads(row[0]) if row else None
    if plate and plate.get("addressId", address_id) == address_id:
        return plate
    return None


def archive_plate(db, identity, plate):
    previous = json.dumps(plate, ensure_ascii=False)
    photo_id = plate.get("photoId") or hashlib.sha256(previous.encode()).hexdigest()
    db.execute("INSERT OR IGNORE INTO address_photo_history VALUES (?, ?, ?, ?, ?, ?)",
               (*identity, photo_id, previous))
    if address_id := plate.get("addressId"):
        db.execute(ARCHIVED_HASHES)
        db.execute("INSERT OR IGNORE INTO archived_address_photo_hashes VALUES (?, ?)", (address_id, photo_id))


def accepted_photo_keys(coverage, streets, street, number):
    canonical = {tokens(entry["name"]) for entry in streets}
    own_name = tokens(street["name"])
    occurrences = Counter(tuple(name) for entry in streets for name in entry["names"])
    unique_names = [
        name for name in street["names"]
        if tuple(name) == own_name or (tuple(name) not in canonical and occurrences[tuple(name)] == 1)
    ]
    for locality, name in product(coverage["names"], unique_names):
        yield coverage["postcode"], " ".join(locality), " ".join(name), number


def bind_legacy_uploads(db, address_id, coverage, streets, street, number):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='uploaded_address_photos'").fetchone():
        db.executemany("""
            UPDATE uploaded_address_photos SET plate=json_set(plate, '$.addressId', ?)
             WHERE postcode=? AND locality=? AND street=? AND number=?
               AND json_extract(plate, '$.addressId') IS NULL
        """, ((address_id, *identity) for identity in accepted_photo_keys(coverage, streets, street, number)))


def retire_uploaded_plates(db, address_id, coverage, streets, street, number):
    identities = set(accepted_photo_keys(coverage, streets, street, number))
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='uploaded_address_photos'").fetchone():
        identities.update(tuple(row) for row in db.execute("""
            SELECT postcode, locality, street, number FROM uploaded_address_photos
             WHERE json_extract(plate, '$.addressId')=?
        """, (address_id,)))
    for identity in identities:
        plate = find_uploaded_plate(db, identity, address_id=address_id)
        if plate:
            db.execute(HISTORY)
            archive_plate(db, identity, plate)
            db.execute("DELETE FROM uploaded_address_photos WHERE postcode=? AND locality=? AND street=? AND number=?",
                       identity)
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='address_photo_history'").fetchone():
        db.execute(ARCHIVED_HASHES)
        db.executemany("""
            INSERT OR IGNORE INTO archived_address_photo_hashes
            SELECT ?, photo_id FROM address_photo_history
             WHERE postcode=? AND locality=? AND street=? AND number=?
               AND coalesce(json_extract(plate, '$.addressId'), ?)=?
        """, ((address_id, *identity, address_id, address_id) for identity in identities))


def upload_scope(db, scope, identity):
    pilot = read_pilot(db)
    if not pilot or not matches_pilot_coverage(pilot[0], scope):
        return (None, None), (identity,)
    requested = tokens(scope["street"])
    streets = [entry for entry in pilot[1] if tokens(entry["name"]) == requested]
    if not streets:
        streets = [entry for entry in pilot[1] if requested in entry["names"]]
    if len(streets) != 1:
        return (None, None), (identity,)
    street = streets[0]
    number = scope["houseNumber"]
    rows = db.execute("SELECT id, verification FROM addresses WHERE street=? AND number=? LIMIT 2",
                      (street["name"], number)).fetchall()
    address_id, verification = rows[0] if len(rows) == 1 else (None, None)
    checked = json.loads(verification) if verification else None
    entrance = checked["entrance"] if checked and entrance_location_current(db, checked, number) else None
    return (address_id, entrance), accepted_photo_keys(pilot[0], pilot[1], street, number)


def archived_photo(db, address_id, identities, pixels):
    if (address_id and db.execute("SELECT 1 FROM sqlite_master WHERE name='archived_address_photo_hashes'").fetchone()
            and db.execute("SELECT 1 FROM archived_address_photo_hashes WHERE address_id=? AND photo_id=?",
                           (address_id, pixels)).fetchone()):
        return True
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='address_photo_history'").fetchone():
        return False
    return any(db.execute("""
        SELECT 1 FROM address_photo_history WHERE postcode=? AND locality=? AND street=? AND number=? AND photo_id=?
           AND coalesce(json_extract(plate, '$.addressId'), ?) IS ?
    """, (*identity, pixels, address_id, address_id)).fetchone() for identity in identities)


def reviewed_street_views(path, postcode, locality, street, number=None):
    if not path.is_file():
        return []
    identity = photo_key(postcode, locality, street, number)
    where = "postcode=? AND locality=? AND street=?"
    if number:
        where += " AND number=?"
    records = []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='reviewed_street_views'").fetchone():
            return records
        for house_number, data in db.execute(f"""
            SELECT number, review FROM reviewed_street_views WHERE {where}
             GROUP BY number HAVING COUNT(*) = 1 ORDER BY number
        """, identity if number else identity[:3]):
            try:
                review = json.loads(data)
                camera_pose(review["viewpoint"])
            except (ValueError, TypeError, KeyError):
                continue
            if isinstance(review.get("literal"), str) and review["literal"]:
                records.append({"number": house_number, "review": review})
    return records


def reviewed_street_view(path, postcode, locality, street, number):
    records = reviewed_street_views(path, postcode, locality, street, number) if number else []
    return records[0]["review"] if len(records) == 1 else None


def uploaded_plate_views(path, postcode, locality, street, number=None):
    if not path.is_file():
        return []
    identity = photo_key(postcode, locality, street, number)
    records = []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='uploaded_address_photos'").fetchone():
            return records
        rows = db.execute("""
            SELECT number, plate FROM uploaded_address_photos
             WHERE postcode=? AND locality=? AND street=? AND (number=? OR ? IS NULL)
        """, (*identity, number))
        for observed, data in rows:
            try:
                plate = json.loads(data)
                camera_pose(plate["viewpoint"])
                if parse_street_plate(plate["literal"], street)[0] != observed or not plate.get("photos"):
                    continue
            except (ValueError, TypeError, KeyError, AttributeError):
                continue
            scope = {"postcode": postcode, "locality": locality, "street": street, "houseNumber": observed}
            (address_id, _), _ = upload_scope(db, scope, (*identity[:3], observed))
            if plate.get("addressId", address_id) == address_id:
                records.append({"number": observed, "plate": plate})
    return records


def read_and_store_plate(path, photo, key, scope, *, permission="owned"):
    if permission not in ("owned", "licensed"):
        raise ValueError("Use an original photo you took or have permission to analyze and display.")
    identity = photo_key(scope["postcode"], scope["locality"], scope["street"], scope["houseNumber"])
    pixels = hashlib.sha256(str(photo.size).encode() + photo.tobytes()).hexdigest()
    gate_at_start = (None, None)
    if path.is_file():
        with registry(path) as db:
            gate_at_start, aliases = upload_scope(db, scope, identity)
            current = find_uploaded_plate(db, identity, address_id=gate_at_start[0])
            if current and current.get("photoId") == pixels:
                return {"status": "saved", "plate": current}
            if archived_photo(db, gate_at_start[0], aliases, pixels):
                return {"status": "saved", "plate": current} if current else {"status": "archived"}
    # The reader receives pixels only. Address and street suffix checks run after the read.
    mark = blind_transcribe(photo, key)
    if not mark or not mark["agrees"] or mark["surface"] == "other":
        return {"status": "unreadable"}
    literal = mark["text"]
    try:
        number, _ = parse_street_plate(literal, scope["street"])
    except ValueError:
        return {"status": "different_plate", "literal": literal}
    if number != scope["houseNumber"]:
        return {"status": "different_plate", "literal": literal}
    x0, y0, x1, y1 = mark["box"]
    try:
        taken = photo.getexif().get_ifd(34665).get(36867)
        captured_at = datetime.strptime(taken, "%Y:%m:%d %H:%M:%S").date().isoformat() if taken else None
    except (TypeError, ValueError, OSError):
        captured_at = None
    plate = {
        "literal": literal,
        "photoId": pixels, "permission": permission, "receivedAt": datetime.now(UTC).isoformat(timespec="seconds"),
        "source": "Uploaded facade photo · Both readings agree",
        "photos": [{
            "image": jpeg_data(photo, 1450), "detail": jpeg_data(mark["crop"], 720),
            "box": [x0 / photo.width, y0 / photo.height, (x1 - x0) / photo.width, (y1 - y0) / photo.height],
            **({"capturedAt": captured_at} if captured_at else {}),
        }],
        **({"appearance": mark["appearance"]} if mark.get("appearance") else {}),
    }
    with registry(path, write=True) as db:
        current_gate, aliases = upload_scope(db, scope, identity)
        if current_gate != gate_at_start:
            return {"status": "gate_changed"}
        db.execute(TABLE)
        db.execute(HISTORY)
        row = db.execute(LOOKUP, identity).fetchone()
        latest = json.loads(row[0]) if row else None
        address_id = current_gate[0]
        if address_id:
            plate["addressId"] = address_id
        current = latest if latest and latest.get("addressId", address_id) == address_id else None
        if current and current.get("photoId") == pixels:
            return {"status": "saved", "plate": current}
        if archived_photo(db, address_id, aliases, pixels):
            return {"status": "saved", "plate": current} if current else {"status": "archived"}
        if latest:
            archive_plate(db, identity, latest)
        db.execute("INSERT OR REPLACE INTO uploaded_address_photos VALUES (?, ?, ?, ?, ?)",
                   (*identity, json.dumps(plate, ensure_ascii=False)))
    return {"status": "saved", "plate": plate}


def camera_pose(value):
    if not isinstance(value, dict) or set(value) != {"pano", "point", "heading", "pitch", "zoom"}:
        raise ValueError("Open a Street View angle with a readable house number.")
    pano = value["pano"]
    point = value["point"]
    if not isinstance(pano, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", pano):
        raise ValueError("Invalid Street View viewpoint.")
    if not isinstance(point, dict) or set(point) != {"lng", "lat"}:
        raise ValueError("Invalid Street View location.")
    fields = ((point["lng"], -180, 180), (point["lat"], -90, 90), (value["heading"], 0, 360),
              (value["pitch"], -90, 90), (value["zoom"], 0, 5))
    if any(type(item) not in (int, float) or not isfinite(item) or not low <= item <= high for item, low, high in fields):
        raise ValueError("Invalid Street View camera angle.")
    return value


def save_uploaded_plate_view(path, scope, literal, viewpoint, photo_id=None):
    if not isinstance(photo_id, str) or not photo_id or not path.is_file():
        return {"status": "photo_changed"}
    identity = photo_key(scope["postcode"], scope["locality"], scope["street"], scope["houseNumber"])
    with registry(path, write=True) as db:
        (address_id, _), _ = upload_scope(db, scope, identity)
        plate = find_uploaded_plate(db, identity, address_id=address_id)
        if not plate:
            return {"status": "photo_changed"}
        if plate["literal"] != literal or plate.get("photoId") != photo_id:
            return {"status": "photo_changed"}
        plate["viewpoint"] = viewpoint
        db.execute("UPDATE uploaded_address_photos SET plate=? WHERE postcode=? AND locality=? AND street=? AND number=?",
                   (json.dumps(plate, ensure_ascii=False), *identity))
        if address_id:
            # Keep the checked photo's camera available after a different photo is uploaded.
            db.execute("""
                UPDATE addresses
                SET verification=json_set(verification, '$.facade.viewpoint', json(?))
                WHERE id=? AND json_extract(verification, '$.facade.photoId')=?
            """, (json.dumps(viewpoint), address_id, photo_id))
    return {"status": "saved", "viewpoint": viewpoint}
