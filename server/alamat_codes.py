"""Durable entrance codes and access scoped to one checkout."""

import hashlib
import json
import re
import secrets
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from time import time

from address_checker import check_address, input_fields, pilot_match
from address_country import COUNTRY_BLOCKS, CountryScopeError
from address_postcodes import shipping_regions, tokens
from address_resolver import SCHEMA, canonical_address, entrance_location_current, matches_pilot_coverage, read_pilot, resolve_match
from entrance_media import photo_path, read_photo
from entrance_review import EntranceEvidenceError, evidence_photo, evidence_pin, street_map, surveyed_address, verified_street_map
from facade_profile import clean_text, recognition_hint

ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
CODE = re.compile(rf"ALM[- ]?([{ALPHABET}]{{4}})[- ]?([{ALPHABET}]{{4}})(?:[- ]?([{ALPHABET}]))?")
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
IDENTITY = re.compile(r"[A-Za-z0-9_-]{1,100}")
DAY = 86400
SHARE_TTL = 15 * 60
TABLES = """
CREATE TABLE IF NOT EXISTS alamat_residents (
    resident_id TEXT PRIMARY KEY NOT NULL,
    address_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alamat_sessions (
    digest TEXT PRIMARY KEY NOT NULL,
    resident_id TEXT NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS alamat_requests (
    request_id TEXT PRIMARY KEY NOT NULL,
    view_digest TEXT UNIQUE NOT NULL,
    input TEXT,
    address_id TEXT,
    site TEXT,
    origin TEXT,
    merchant_name TEXT,
    checkout_digest TEXT UNIQUE,
    expires_at INTEGER NOT NULL,
    approved_resident TEXT,
    approved_address TEXT,
    share_until INTEGER,
    delivery TEXT,
    redeemed_at INTEGER
);
CREATE INDEX IF NOT EXISTS alamat_requests_expiry ON alamat_requests (expires_at);
CREATE TABLE IF NOT EXISTS alamat_invites (
    digest TEXT PRIMARY KEY NOT NULL,
    request_id TEXT UNIQUE NOT NULL,
    resident_id TEXT NOT NULL,
    address_id TEXT NOT NULL,
    expires_at INTEGER NOT NULL
);
"""
REVIEW_TABLE = """
CREATE TABLE IF NOT EXISTS alamat_entrance_reviews (
    request_id TEXT PRIMARY KEY NOT NULL REFERENCES alamat_requests (request_id) ON DELETE CASCADE,
    address TEXT NOT NULL,
    pin TEXT,
    photo BLOB,
    CHECK (pin IS NULL OR photo IS NULL)
);
"""
DELIVERY_DETAILS_TABLE = """
CREATE TABLE IF NOT EXISTS alamat_delivery_details (
    address_id TEXT PRIMARY KEY NOT NULL,
    entrance TEXT NOT NULL,
    approach_street TEXT NOT NULL,
    recognition_hint TEXT,
    handoff_notes TEXT
)
"""


class Unavailable(Exception):
    """A request, invitation or grant expired or is inaccessible."""


class ClaimConflict(ValueError):
    """A reviewed binding conflicts with an existing claim."""


class InvalidAlamatCode(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


class BetaAdmissionError(ValueError):
    def __init__(self, preview):
        self.code = preview["reason"]
        super().__init__(preview["issues"][0]["message"] if preview["issues"]
                         else "Address claims are not yet available for this area.")


def token():
    return secrets.token_urlsafe(32)


def digest(value):
    if not isinstance(value, str) or not TOKEN.fullmatch(value):
        raise Unavailable
    return hashlib.sha256(value.encode()).hexdigest()


def code_checksum(value):
    # Odd weights are invertible modulo 32, so every single-symbol replacement changes the check character.
    return ALPHABET[sum((2 * index + 1) * ALPHABET.index(symbol) for index, symbol in enumerate(value)) % len(ALPHABET)]


def normalize_code(code):
    match = (CODE.fullmatch(code.strip().upper())
             if isinstance(code, str) and len(code) <= 24 and code.isascii() else None)
    if not match:
        raise InvalidAlamatCode("invalid_alamat_code", "Enter a valid Alamat Code.")
    first, second, check_character = match.groups()
    canonical = f"ALM-{first}-{second}"
    if check_character:
        if check_character != code_checksum(first + second):
            raise InvalidAlamatCode("invalid_code_checksum", "Check the Alamat Code. A character may have been mistyped.")
        canonical += f"-{check_character}"
    return canonical


def random_code():
    value = "".join(secrets.choice(ALPHABET) for _ in range(8))
    return f"ALM-{value[:4]}-{value[4:]}-{code_checksum(value)}"


@contextmanager
def registry(path, *, write=False):
    database = path if write else Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(database, uri=not write)) as db, db:
        db.row_factory = sqlite3.Row
        # The first claim can open a legacy registry or accept a pending address
        # before an operator imports the first reviewed snapshot.
        if write:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'alamat_invites'").fetchone():
                db.executescript(SCHEMA + TABLES)
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE")
            db.execute(REVIEW_TABLE)
            db.execute(DELIVERY_DETAILS_TABLE)
        else:
            db.execute("BEGIN")
        yield db


def verified_entrance(db, address_id):
    row = db.execute("""
        SELECT a.street, a.number, a.verification, p.coverage
          FROM addresses a CROSS JOIN pilot p
         WHERE a.id = ? AND a.verification IS NOT NULL
           AND NOT EXISTS (
             SELECT 1 FROM addresses b
              WHERE b.street = a.street AND b.number = a.number AND b.id != a.id
           )
    """, (address_id,)).fetchone()
    if row is None:
        return None
    verification = json.loads(row["verification"])
    if not entrance_location_current(db, verification, row["number"]):
        return None
    entrance = verification["entrance"]
    approach = verification["approachStreet"]
    hint = recognition_hint((verification.get("facade") or {}).get("appearance"))
    override = None
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='alamat_delivery_details'").fetchone():
        override = db.execute(
            "SELECT entrance, approach_street, recognition_hint, handoff_notes FROM alamat_delivery_details WHERE address_id=?",
            (address_id,),
        ).fetchone()
        if override and (json.loads(override["entrance"]) != entrance or override["approach_street"] != approach):
            override = None
    details = {}
    if override and override["recognition_hint"]:
        hint = override["recognition_hint"]
        details["residentRecognitionHint"] = hint
    if hint:
        details["recognitionHint"] = hint
    if override and override["handoff_notes"]:
        details["handoffNotes"] = override["handoff_notes"]
    return {
        "address": canonical_address(json.loads(row["coverage"]), row["street"], row["number"]),
        "entrance": entrance,
        "approachStreet": approach,
        **({"deliveryDetails": details} if details else {}),
    }


def entrance_views(db, address_id, address, *, resident_gate=None):
    result = {"entrancePreview": {"address": address}}
    row = db.execute("SELECT verification FROM addresses WHERE id = ?", (address_id,)).fetchone()
    media = (json.loads(row["verification"] or "{}").get("entranceMedia") if row else None)
    if media and (media["visibility"] == "public" or resident_gate is not None) and photo_path(media["assetKey"]):
        result["entrancePreview"]["image"] = {"url": f"/v1/claim/entrance-media/{media['assetKey']}", "kind": "photo"}
    elif resident_gate is not None:
        if map_view := verified_street_map(address, resident_gate, read_pilot(db)):
            result["streetMap"] = map_view
    return result


def claim_photo(path, key, session):
    with registry(path) as db:
        matches = db.execute("""
            SELECT id, json_extract(verification, '$.entranceMedia.visibility') AS visibility
              FROM addresses WHERE json_extract(verification, '$.entranceMedia.assetKey') = ? LIMIT 2
        """, (key,)).fetchall()
        if len(matches) != 1:
            return None
        match = matches[0]
        if match["visibility"] == "resident":
            resident = active_session(db, session, int(time()))
            if not resident or resident["address_id"] != match["id"]:
                return None
        elif match["visibility"] != "public":
            return None
        return read_photo(key) if verified_entrance(db, match["id"]) else None


def issue_code(db, address_id, entrance):
    existing = db.execute("SELECT code FROM alamat_codes WHERE address_id = ?", (address_id,)).fetchone()
    if existing:
        return existing["code"]
    address = entrance["address"]
    for _ in range(32):
        code = random_code()
        legacy_code = code.rsplit("-", 1)[0]
        if db.execute("""
            INSERT INTO alamat_codes (address_id, code, street, number)
            SELECT ?, ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM alamat_codes WHERE code = ?)
            ON CONFLICT(code) DO NOTHING
        """, (address_id, code, address["street"], address["houseNumber"], legacy_code)).rowcount:
            return code
    raise sqlite3.OperationalError("Unable to allocate an Alamat Code")


def code_street_history(db, number=None):
    # Older registries have only the street spelling from code issuance.
    db.execute("""CREATE TABLE IF NOT EXISTS alamat_code_street_history (
        address_id TEXT NOT NULL REFERENCES alamat_codes(address_id), street TEXT NOT NULL,
        PRIMARY KEY (address_id, street)
    )""")
    query = "SELECT address_id, street FROM alamat_code_street_history"
    if number is not None:
        query += " WHERE address_id IN (SELECT address_id FROM alamat_codes WHERE number = ?)"
    history = {}
    for address_id, street in db.execute(query, () if number is None else (number,)):
        history.setdefault(address_id, set()).add(street)
    return history


def beta_match(db, fields, feedback, *, allow_street_review=True):
    for issue in feedback["issues"]:
        if issue["code"] in COUNTRY_BLOCKS:
            status = "unsupported_country" if issue["code"] == "unsupported_country" else "needs_correction"
            return {"status": status, "reason": issue["code"], "issues": [issue]}, None
    pilot = read_pilot(db)
    parsed = pilot_match(fields, *pilot) if pilot else {"reason": "out_of_coverage"}
    if feedback["issues"]:
        return {"status": "needs_correction", "reason": feedback["issues"][0]["code"],
                "issues": feedback["issues"]}, None
    if isinstance(parsed, tuple):
        match = resolve_match(db, pilot[0], parsed)
        address = canonical_address(pilot[0], *parsed)
        if match["status"] == "resolved":
            return {"status": "eligible", "issues": [], "address": address}, match["addressId"]
        fallback = {"status": "needs_review", "issues": [], "address": address}
    else:
        reason = parsed["reason"]
        if reason != "out_of_coverage":
            issue = {"field": "address", "code": reason, "message": parsed["question"]}
            return {"status": "needs_correction", "reason": reason, "issues": [issue]}, None
        fallback = {"status": "out_of_coverage", "reason": reason, "issues": []}
    survey = surveyed_address(fields) if allow_street_review else None
    if survey:
        return {"status": "entrance_details_needed", "address": survey, "issues": []}, None
    return fallback, None


def claim_preview(path, payload, *, allow_street_review=True):
    if not isinstance(payload, dict) or set(payload) - {"address", "postcode", "city", "state", "countryCode"}:
        raise ValueError("Use address fields.")
    fields, _ = input_fields(payload)
    feedback = check_address(payload, path, None)
    with (registry(path) if Path(path).exists() else closing(sqlite3.connect(":memory:"))) as db:
        preview, address_id = beta_match(db, fields, feedback, allow_street_review=allow_street_review)
        if preview["status"] == "eligible":
            preview.update(entrance_views(db, address_id, preview["address"]))
        return preview


def start_request(path, payload, *, site=None, origin=None, merchant_name=None, reserve_google=None, beta=False):
    if not isinstance(payload, dict):
        raise ValueError("Enter address data.")
    if "code" in payload:
        if not site or set(payload) != {"code"}:
            raise ValueError("Use one address or code.")
        entered = normalize_code(payload["code"])
        fields = None
    elif payload or not site:
        if set(payload) - {"address", "postcode", "city", "state", "countryCode"}:
            raise ValueError("Use address fields.")
        fields, _ = input_fields(payload)
        entered = ", ".join(value for value in fields.values() if value)
    else:
        fields, entered = None, None
    feedback = check_address({**payload, "mode": "quick" if beta else "submit"},
                             path, None if beta else reserve_google) if fields else None
    if feedback:
        for item in feedback["issues"]:
            if item["code"] in COUNTRY_BLOCKS:
                raise CountryScopeError(item["code"])

    request_id = secrets.token_hex(8)
    view_token = token()
    checkout_token = token() if site else None
    with registry(path, write=True) as db:
        now = int(time())
        db.execute("DELETE FROM alamat_requests WHERE expires_at <= ?", (now,))
        address_id = None
        review_address = None
        if beta:
            preview, address_id = beta_match(db, fields, feedback, allow_street_review=not site)
            if preview["status"] == "entrance_details_needed":
                review_address = preview["address"]
            elif preview["status"] not in ("eligible", "needs_review"):
                raise BetaAdmissionError(preview)
        elif fields:
            pilot = read_pilot(db)
            if feedback["status"] not in ("fix", "confirm") and pilot:
                coverage, streets = pilot
                address_id = resolve_match(db, coverage, pilot_match(fields, coverage, streets)).get("addressId")
        elif entered:
            row = db.execute("SELECT address_id FROM alamat_codes WHERE code = ?", (entered,)).fetchone()
            address_id = row["address_id"] if row else None
        db.execute("""
            INSERT INTO alamat_requests (
                request_id, view_digest, input, address_id, site, origin, merchant_name,
                checkout_digest, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (request_id, digest(view_token), entered, address_id, site, origin, merchant_name,
              digest(checkout_token) if checkout_token else None, now + 7 * DAY))
        if review_address:
            db.execute("INSERT INTO alamat_entrance_reviews (request_id, address) VALUES (?, ?)",
                       (request_id, json.dumps(review_address)))
    result = {"requestId": request_id, "viewToken": view_token}
    if checkout_token:
        result["checkoutToken"] = checkout_token
    if feedback:
        result["issues"] = feedback["issues"]
    return result


def pending_requests(path):
    with registry(path, write=True) as db:
        return [dict(row) for row in db.execute("""
            SELECT r.request_id, r.input, r.address_id, r.merchant_name,
                   CASE WHEN e.photo IS NOT NULL THEN 'photo' WHEN e.pin IS NOT NULL THEN 'pin' END AS entrance_evidence
              FROM alamat_requests r LEFT JOIN alamat_entrance_reviews e USING (request_id)
             WHERE r.expires_at > ? AND r.input IS NOT NULL AND r.approved_resident IS NULL
               AND (e.request_id IS NULL OR e.photo IS NOT NULL OR e.pin IS NOT NULL)
        """, (int(time()),)) if row["address_id"] or not CODE.fullmatch(row["input"])]


def review_evidence(path, request_id):
    with registry(path, write=True) as db:
        row = db.execute("""
            SELECT e.address, e.pin, e.photo FROM alamat_entrance_reviews e JOIN alamat_requests r USING (request_id)
             WHERE r.request_id = ? AND r.expires_at > ? AND r.input IS NOT NULL
               AND (e.pin IS NOT NULL OR e.photo IS NOT NULL)
        """, (request_id, int(time()))).fetchone()
        if row is None:
            raise Unavailable
        return json.loads(row["address"]), json.loads(row["pin"]) if row["pin"] else None, row["photo"]


def invite_resident(path, request_id, resident_id, address_id):
    if not isinstance(resident_id, str) or not IDENTITY.fullmatch(resident_id):
        raise ValueError("Use a stable opaque resident ID.")
    secret = token()
    with registry(path, write=True) as db:
        now = int(time())
        request = db.execute(
            "SELECT input, address_id FROM alamat_requests WHERE request_id = ? AND expires_at > ?",
            (request_id, now),
        ).fetchone()
        if request is None or request["input"] is None:
            raise Unavailable
        recovery = CODE.fullmatch(request["input"]) is not None
        if recovery and not request["address_id"]:
            raise Unavailable
        if request["address_id"] and request["address_id"] != address_id:
            raise ClaimConflict("The request matched another entrance.")
        entrance = verified_entrance(db, address_id)
        if not entrance:
            raise ClaimConflict("The entrance and approach must be verified and unique.")
        review = db.execute("SELECT address, (pin IS NOT NULL OR photo IS NOT NULL) AS submitted "
                            "FROM alamat_entrance_reviews WHERE request_id = ?", (request_id,)).fetchone()
        if review:
            address = json.loads(review["address"])
            coverage, streets = read_pilot(db)
            names = [street["name"] for street in streets if tokens(address["street"]) in street["names"]]
            verified = entrance["address"]
            if (not review["submitted"] or names != [verified["street"]]
                    or not matches_pilot_coverage(coverage, address)
                    or any(address[key] != verified[key] for key in ("houseNumber", "countryCode"))):
                raise ClaimConflict("The submitted evidence must be reviewed against this exact address.")
        existing = db.execute(
            "SELECT address_id FROM alamat_residents WHERE resident_id = ?", (resident_id,),
        ).fetchone()
        if recovery and existing is None:
            raise ClaimConflict("Code recovery requires a previously verified resident of this entrance.")
        if existing and existing[0] != address_id:
            raise ClaimConflict("This resident already claimed an entrance.")
        db.execute("DELETE FROM alamat_invites WHERE expires_at <= ? OR request_id = ?", (now, request_id))
        db.execute("INSERT INTO alamat_invites VALUES (?, ?, ?, ?, ?)",
                   (digest(secret), request_id, resident_id, address_id, now + DAY))
    return secret


def revoke_resident(path, resident_id):
    with registry(path, write=True) as db:
        db.execute("""
            UPDATE alamat_requests SET share_until = 0, delivery = NULL
             WHERE approved_resident = ? AND redeemed_at IS NULL
        """, (resident_id,))
        db.execute("DELETE FROM alamat_invites WHERE resident_id = ?", (resident_id,))
        db.execute("DELETE FROM alamat_sessions WHERE resident_id = ?", (resident_id,))
        db.execute("DELETE FROM alamat_residents WHERE resident_id = ?", (resident_id,))


def confirm_invite(path, secret):
    invite_digest = digest(secret)
    session, view = token(), token()
    with registry(path, write=True) as db:
        now = int(time())
        invite = db.execute("""
            SELECT i.* FROM alamat_invites i JOIN alamat_requests r USING (request_id)
             WHERE i.digest = ? AND i.expires_at > ? AND r.expires_at > ?
        """, (invite_digest, now, now)).fetchone()
        if invite is None:
            raise Unavailable
        resident_id, address_id = invite["resident_id"], invite["address_id"]
        entrance = verified_entrance(db, address_id)
        if not entrance:
            raise Unavailable
        db.execute("INSERT OR IGNORE INTO alamat_residents VALUES (?, ?)", (resident_id, address_id))
        bound = db.execute("SELECT address_id FROM alamat_residents WHERE resident_id = ?", (resident_id,)).fetchone()
        if bound[0] != address_id:
            raise ClaimConflict("This resident already claimed an entrance.")
        code = issue_code(db, address_id, entrance)
        db.execute("DELETE FROM alamat_invites WHERE digest = ?", (invite_digest,))
        db.execute("DELETE FROM alamat_sessions WHERE expires_at <= ?", (now,))
        db.execute("INSERT INTO alamat_sessions VALUES (?, ?, ?)", (digest(session), resident_id, now + 30 * DAY))
        db.execute("UPDATE alamat_requests SET view_digest = ?, address_id = ?, input = NULL WHERE request_id = ?",
                   (digest(view), address_id, invite["request_id"]))
        db.execute("DELETE FROM alamat_entrance_reviews WHERE request_id = ?", (invite["request_id"],))
    return {"viewToken": view, "alamatCode": code}, session


def active_session(db, session, now):
    if not session or not TOKEN.fullmatch(session):
        return None
    return db.execute("""
        SELECT r.resident_id, r.address_id, c.code
          FROM alamat_sessions s JOIN alamat_residents r USING (resident_id)
          JOIN alamat_codes c USING (address_id)
         WHERE s.digest = ? AND s.expires_at > ?
    """, (digest(session), now)).fetchone()


def current_request(db, view_token, now):
    request = db.execute("SELECT * FROM alamat_requests WHERE view_digest = ? AND expires_at > ?",
                         (digest(view_token), now)).fetchone()
    if request is None:
        raise Unavailable
    return request


def current_entrance_review(db, request_id):
    # Read-only status lookups can still encounter registries from before review submissions.
    if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'alamat_entrance_reviews'").fetchone():
        return db.execute("""
            SELECT address, CASE WHEN photo IS NOT NULL THEN 'photo' WHEN pin IS NOT NULL THEN 'pin' END AS evidence
              FROM alamat_entrance_reviews WHERE request_id = ?
        """, (request_id,)).fetchone()
    return None


def submit_entrance_evidence(path, payload, session):
    if not isinstance(payload, dict) or set(payload) not in ({"viewToken", "pin"}, {"viewToken", "photo"}):
        raise EntranceEvidenceError("Choose either an entrance photo or a map pin.")
    view = payload["viewToken"]
    with registry(path) as db:
        request = current_request(db, view, int(time()))
        review = current_entrance_review(db, request["request_id"])
        if review is None:
            raise Unavailable
    if review["evidence"]:
        return request_status(path, view, session)
    address = json.loads(review["address"])
    pin = json.dumps(evidence_pin(address["street"], payload["pin"])) if "pin" in payload else None
    photo = evidence_photo(payload["photo"]) if "photo" in payload else None
    with registry(path, write=True) as db:
        request = current_request(db, view, int(time()))
        db.execute("""
            UPDATE alamat_entrance_reviews SET pin = ?, photo = ?
             WHERE request_id = ? AND pin IS NULL AND photo IS NULL
        """, (pin, photo, request["request_id"]))
    return request_status(path, view, session)


def matching_resident(db, session, request, now):
    resident = active_session(db, session, now)
    address_id = request["address_id"] or request["approved_address"]
    use_saved = request["site"] and request["input"] is None and address_id is None
    if resident and (use_saved or address_id == resident["address_id"]):
        return resident
    return None


def request_status(path, view, session):
    now = int(time())
    with registry(path) as db:
        request = current_request(db, view, now)
        info = {"requestId": request["request_id"], "status": "pending_review", "merchantName": request["merchant_name"]}
        review = current_entrance_review(db, request["request_id"]) if not request["site"] else None
        if review:
            address = json.loads(review["address"])
            info["address"] = address
            if review["evidence"]:
                info["entranceEvidence"] = review["evidence"]
            else:
                info.update(status="entrance_details_needed", streetMap=street_map(address["street"], address["houseNumber"]))
        resident = matching_resident(db, session, request, now)
        address_id = resident["address_id"] if resident else request["address_id"]
        if address_id and (resident or not request["site"]):
            if entrance := verified_entrance(db, address_id):
                if not request["site"]:
                    info.update(entrance_views(db, address_id, entrance["address"],
                                               resident_gate=entrance["entrance"] if resident else None))
                if resident:
                    info.update(entrance, alamatCode=resident["code"],
                                status="approved" if request["share_until"] is not None else "ready")
        return info


def saved_address(path, session):
    if session and TOKEN.fullmatch(session):
        with registry(path) as db:
            resident = active_session(db, session, int(time()))
            if resident:
                entrance = verified_entrance(db, resident["address_id"])
                if entrance:
                    views = entrance_views(db, resident["address_id"], entrance["address"], resident_gate=entrance["entrance"])
                    return {"status": "ready", "alamatCode": resident["code"], **entrance, **views}
    return {"status": "none"}


def update_delivery_details(path, payload, session):
    limits = {"recognitionHint": 200, "handoffNotes": 240}
    if not isinstance(payload, dict) or payload.keys() != limits.keys():
        raise ValueError("Provide an entrance description and delivery instructions.")
    values = []
    for field, limit in limits.items():
        value = payload[field]
        cleaned = clean_text(value, limit)
        if not isinstance(value, str) or len(value) > limit or (value.strip() and not cleaned):
            raise ValueError("Check the length and characters in your delivery details.")
        values.append(cleaned)
    with registry(path, write=True) as db:
        resident = active_session(db, session, int(time()))
        entrance = verified_entrance(db, resident["address_id"]) if resident else None
        if not entrance:
            raise Unavailable
        db.execute("""
            INSERT INTO alamat_delivery_details VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(address_id) DO UPDATE SET entrance=excluded.entrance, approach_street=excluded.approach_street,
                recognition_hint=excluded.recognition_hint, handoff_notes=excluded.handoff_notes
        """, (resident["address_id"], json.dumps(entrance["entrance"]), entrance["approachStreet"], *values))
        return verified_entrance(db, resident["address_id"]).get("deliveryDetails", {})


def approve_checkout(path, view, session):
    with registry(path, write=True) as db:
        now = int(time())
        request = current_request(db, view, now)
        resident = matching_resident(db, session, request, now)
        if not request["site"] or not resident or request["share_until"] is not None:
            raise Unavailable
        entrance = verified_entrance(db, resident["address_id"])
        if not entrance:
            raise Unavailable
        delivery = {"checkoutRef": request["request_id"], "alamatCode": resident["code"], **entrance}
        if "deliveryDetails" in delivery:
            delivery["deliveryDetails"].pop("residentRecognitionHint", None)
        region = shipping_regions().get(entrance["address"]["postcode"])
        if region:
            delivery["address"].update(city=region[0], state=region[1])
        db.execute("""
            UPDATE alamat_requests
               SET approved_resident = ?, approved_address = ?, share_until = ?, delivery = ?, input = NULL
             WHERE request_id = ?
        """, (resident["resident_id"], resident["address_id"], min(now + SHARE_TTL, request["expires_at"]),
              json.dumps(delivery), request["request_id"]))
    return {"status": "approved"}


def redeem_checkout(path, site, origin, checkout_token):
    checkout_digest = digest(checkout_token)
    with registry(path, write=True) as db:
        now = int(time())
        request = db.execute("""
            SELECT * FROM alamat_requests WHERE checkout_digest = ? AND site = ? AND origin = ?
        """, (checkout_digest, site, origin)).fetchone()
        if request is None or request["expires_at"] <= now:
            raise Unavailable
        if request["share_until"] is None:
            return {"status": "pending"}
        if request["share_until"] <= now or request["redeemed_at"] is not None:
            raise Unavailable
        resident = db.execute(
            "SELECT address_id FROM alamat_residents WHERE resident_id = ?", (request["approved_resident"],),
        ).fetchone()
        current = verified_entrance(db, resident[0]) if resident and resident[0] == request["approved_address"] else None
        delivery = json.loads(request["delivery"]) if request["delivery"] else None
        if not current or not delivery or any(current[key] != delivery[key] for key in ("entrance", "approachStreet")):
            raise Unavailable
        db.execute("UPDATE alamat_requests SET redeemed_at = ?, delivery = NULL WHERE request_id = ?",
                   (now, request["request_id"]))
        return {"status": "released", **delivery}
