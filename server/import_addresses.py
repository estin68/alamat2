"""Replace the pilot registry with a reviewed JSON snapshot."""

import argparse
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime
from functools import cache
from pathlib import Path

from address_country import outside_malaysia, country_code
from address_photo_evidence import bind_legacy_uploads, retire_uploaded_plates
from address_postcodes import POSTCODE, tokens
from address_resolver import SCHEMA, registry_path, street_name_owners, valid_number
from alamat_codes import code_street_history
from entrance_media import photo_metadata
from map_address_registry import SAME_DOOR_METERS, point

TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})")


def name(value, field):
    if not isinstance(value, str) or not tokens(value):
        raise ValueError(f"{field} must be nonempty text")
    return value.strip()


def aliases(record, canonical):
    values = record.get("aliases", [])
    if not isinstance(values, list):
        raise ValueError("aliases must be an array")
    return sorted({tokens(canonical), *(tokens(name(value, "alias")) for value in values)})


def street_migration(previous_streets, previous, imported_streets):
    """Match registered streets across snapshots while preserving an unchanged canonical name."""
    incoming = street_name_owners(imported_streets.values())

    @cache
    def current_name(street):
        label = tokens(street)
        prior = {label} if label in previous_streets else previous.get(label, {label})
        if len(prior) != 1:
            raise ValueError("The historical street name is ambiguous")
        old, = prior
        if old in incoming.get(old, ()):
            return old
        names = {label, old}
        if old in previous_streets:
            names.update(map(tuple, previous_streets[old]["names"]))
        matches = {candidate for name in names for candidate in incoming.get(name, ())}
        if not matches:
            return old
        if len(matches) == 1 and any(name in incoming and (name == old or len(previous.get(name, ())) <= 1)
                                     for name in names):
            return matches.pop()
        raise ValueError("The street rename is ambiguous; check the registered aliases")

    return current_name


def verification_for(value):
    if value is None:
        return None
    entrance = value["entrance"]
    for axis, limit in (("lat", 90), ("lng", 180)):
        coordinate = entrance.get(axis)
        if type(coordinate) not in (float, int) or not -limit <= coordinate <= limit:
            raise ValueError(f"entrance.{axis} must be a valid coordinate")
    evidence = value["evidence"]
    source = evidence["source"]
    if source not in ("field_check", "resident_confirmation", "reviewed_imagery"):
        raise ValueError("evidence.source must describe how the door and approach were verified")
    checked_at = evidence["checkedAt"]
    if not isinstance(checked_at, str) or not TIMESTAMP.fullmatch(checked_at):
        raise ValueError("evidence.checkedAt must be an ISO 8601 timestamp with a timezone")
    datetime.fromisoformat(checked_at)
    verification = {
        "entrance": {"lat": entrance["lat"], "lng": entrance["lng"]},
        "approachStreet": name(value["approachStreet"], "approachStreet"),
        "evidence": {"source": source, "checkedAt": checked_at},
    }
    if "entranceMedia" in value:
        verification["entranceMedia"] = photo_metadata(value["entranceMedia"])
    return verification


def import_registry(snapshot, path):
    try:
        coverage = snapshot["coverage"]
        locality = name(coverage["locality"], "coverage.locality")
        declared = country_code(coverage["countryCode"]) if "countryCode" in coverage else None
        if outside_malaysia(locality, declared):
            raise ValueError("Pilot coverage must be in Malaysia.")
        postcode = coverage["postcode"]
        if not isinstance(postcode, str) or not POSTCODE.fullmatch(postcode):
            raise ValueError("coverage.postcode must be a five-digit string")
        coverage = {"locality": locality, "postcode": postcode, "names": aliases(coverage, locality)}

        if not isinstance(snapshot["streets"], list) or not isinstance(snapshot["addresses"], list):
            raise ValueError("streets and addresses must be arrays")
        streets = {}
        for entry in snapshot["streets"]:
            canonical = name(entry["name"], "street.name")
            identity = tokens(canonical)
            if identity in streets:
                raise ValueError("Duplicate canonical street")
            streets[identity] = {"name": canonical, "names": aliases(entry, canonical)}
        if not streets:
            raise ValueError("At least one pilot street is required")

        records = {}
        for entry in snapshot["addresses"]:
            address_id = entry["addressId"]
            if not isinstance(address_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", address_id):
                raise ValueError("addressId must be a stable, opaque identifier")
            if address_id in records:
                raise ValueError("Duplicate addressId")
            street = name(entry["street"], "address.street")
            if tokens(street) not in streets:
                raise ValueError("Address street must be listed under streets")
            raw_number = entry["houseNumber"]
            normalized = tokens(raw_number) if isinstance(raw_number, str) else ()
            if len(normalized) != 1 or not valid_number(normalized[0]) or raw_number.strip().casefold() != normalized[0]:
                raise ValueError("houseNumber must be digits followed by at most one letter")
            verification = verification_for(entry.get("verification"))
            records[address_id] = (
                streets[tokens(street)]["name"], normalized[0].upper(),
                json.dumps(verification) if verification is not None else None,
            )
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError("Invalid registry snapshot fields") from error

    with closing(sqlite3.connect(path)) as db:
        db.executescript(SCHEMA)
        with db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT coverage, streets FROM pilot WHERE id = 1").fetchone()
            old_coverage = json.loads(previous[0]) if previous else coverage
            if previous:
                if tokens(old_coverage["locality"]) != tokens(locality) or old_coverage["postcode"] != postcode:
                    raise ValueError("Import a different pilot area into a separate database")
            previous_streets = {tokens(entry["name"]): entry for entry in json.loads(previous[1])} if previous else {}
            previous_names = street_name_owners(previous_streets.values())
            street_key = street_migration(previous_streets, previous_names, streets)
            history = code_street_history(db)
            remember_names = []
            door_ids = {}
            for address_id, (street, number, _) in records.items():
                door_ids.setdefault((tokens(street), number), set()).add(address_id)
            renamed_codes = []
            for address_id, street, number, issued in db.execute("""
                SELECT id, street, number, 0 FROM addresses
                UNION ALL SELECT address_id, street, number, 1 FROM alamat_codes
            """):
                if not issued and address_id not in records:
                    continue
                identity = street_key(street)
                if issued and (identity not in streets or identity != tokens(street)):
                    matches = {key for alias in history.get(address_id, ()) if (key := street_key(alias)) in streets}
                    if identity in streets:
                        matches.add(identity)
                    if len(matches) > 1:
                        raise ValueError("The issued door's historical street names are ambiguous")
                    if matches:
                        identity = matches.pop()
                record = records.get(address_id)
                if record and (tokens(record[0]), record[1]) != (identity, number):
                    raise ValueError("An existing addressId cannot be assigned to another address")
                if issued:
                    ids = door_ids.setdefault((identity, number), set())
                    if ids and address_id not in ids:
                        raise ValueError("Keep the issued addressId for this street and house number")
                    ids.add(address_id)
                    label = tokens(street)
                    prior = previous_streets.get(label)
                    if prior is None and len(owners := previous_names.get(label, ())) == 1:
                        prior = previous_streets[next(iter(owners))]
                    labels = {label}
                    if prior:
                        labels.update(tuple(name) for name in prior["names"] if len(previous_names[tuple(name)]) == 1)
                    remember_names.extend((address_id, " ".join(name)) for name in labels
                                          if " ".join(name) not in history.get(address_id, ()))
                    if identity in streets and street != streets[identity]["name"]:
                        renamed_codes.append((streets[identity]["name"], address_id))
            db.executemany("INSERT OR IGNORE INTO alamat_code_street_history VALUES (?, ?)", remember_names)
            db.executemany("UPDATE alamat_codes SET street = ? WHERE address_id = ?", renamed_codes)
            for address_id, street, number, verification in db.execute("""
                SELECT id, street, number, verification FROM addresses
                WHERE json_extract(verification, '$.recordedVia') IN ('map_review', 'dual_view')
            """):
                identity = street_key(street)
                ids = door_ids.setdefault((identity, number), set())
                if ids - {address_id}:
                    raise ValueError("Use the saved map addressId for this street and house number")
                ids.add(address_id)
                if identity not in streets:
                    streets[identity] = previous_streets[identity]
                if address_id in records:
                    street, number, incoming = records[address_id]
                    if incoming is not None:
                        checked = json.loads(incoming)
                        saved = json.loads(verification)
                        if datetime.fromisoformat(checked["evidence"]["checkedAt"]) >= datetime.fromisoformat(saved["evidence"]["checkedAt"]):
                            gap = point(checked["entrance"]).distance(point(saved["entrance"])) * 111_320
                            if gap <= SAME_DOOR_METERS:
                                for key in ("footprint", "facade", "viewpoint"):
                                    if saved.get(key):
                                        checked[key] = saved[key]
                            verification = json.dumps({**checked, "recordedVia": "map_review"})
                records[address_id] = streets[identity]["name"], number, verification
            photo_keys = set()
            for _, _, verification in records.values():
                if verification is not None and (photo := json.loads(verification).get("entranceMedia")):
                    if photo["assetKey"] in photo_keys:
                        raise ValueError("An entrance photo key must belong to one address only.")
                    photo_keys.add(photo["assetKey"])
            for address_id, street, number, verification, unique_address in db.execute("""
                SELECT a.id, a.street, a.number, a.verification, NOT EXISTS (
                    SELECT 1 FROM addresses b WHERE b.street=a.street AND b.number=a.number AND b.id<>a.id
                )
                FROM addresses a WHERE a.verification IS NOT NULL
            """):
                street_entry = previous_streets.get(tokens(street))
                if not street_entry:
                    continue
                replacement = records.get(address_id)
                if replacement and replacement[2]:
                    old_point = point(json.loads(verification)["entrance"])
                    new_point = point(json.loads(replacement[2])["entrance"])
                    if old_point.distance(new_point) * 111_320 <= SAME_DOOR_METERS:
                        if unique_address:
                            bind_legacy_uploads(db, address_id, old_coverage, previous_streets.values(), street_entry, number)
                        continue
                retire_uploaded_plates(db, address_id, old_coverage, previous_streets.values(), street_entry, number)
            db.execute("INSERT OR REPLACE INTO pilot VALUES (1, ?, ?)",
                       (json.dumps(coverage), json.dumps(list(streets.values()))))
            db.execute("DELETE FROM addresses")
            db.executemany("INSERT INTO addresses VALUES (?, ?, ?, ?)",
                           [(address_id, *record) for address_id, record in records.items()])
            if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'alamat_invites'").fetchone():
                # Unissued IDs disappear with the snapshot. Reuse must go through operator review again.
                retained = "SELECT id FROM addresses UNION ALL SELECT address_id FROM alamat_codes"
                db.execute(f"DELETE FROM alamat_invites WHERE address_id NOT IN ({retained})")
                db.execute("UPDATE alamat_requests SET address_id = NULL "
                           f"WHERE input IS NOT NULL AND address_id NOT IN ({retained})")
    return len(records)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--database", type=Path, default=registry_path())
    args = parser.parse_args()
    try:
        with args.snapshot.open(encoding="utf-8") as source:
            snapshot = json.load(source)
        count = import_registry(snapshot, args.database)
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f"Import failed: {error}\n")
    print(f"Imported {count} address records.")


if __name__ == "__main__":
    main()
