"""Local review of sampled street photos. Persist the feedback and plate, separately from entrance coordinates."""
import argparse
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import sqlite3
from contextlib import closing
from math import isfinite
from tempfile import TemporaryDirectory, gettempdir

from shapely import transform
from shapely.geometry import LineString, MultiLineString, Point, shape
from shapely.ops import linemerge, nearest_points, unary_union

from address_resolver import registry_path
from facade_index import clear_street_crossing, project_road, ray
from facade_transcription import normalized_box, valid_box
from google_selection_reader import demo_slash_suggestion, plate_number, plate_text
from google_survey_capture import SIZE, StreetClient, SurveyPause, center, gate_pixels, google_key, image_ray
from street_survey import inventory, road_position


PAGE_ROUTE = re.compile(r"/alamat/street-review/([a-z0-9-]{1,80})(?:\.html|/(data|photo/([0-9]{1,5})(/detail)?))?")
API_ROUTE = "/api/addresses/street-photo-review"
ACTIONS = {"correct", "unreadable", "missed", "other", "pending"}
STREET_SIDE_METERS = 5.5
CAPTURE_SCOPE_METERS = 18

SCHEMA = """
    CREATE TABLE IF NOT EXISTS street_review_batches (id TEXT PRIMARY KEY, street TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS street_review_frames (
        batch TEXT NOT NULL REFERENCES street_review_batches(id), frame INTEGER NOT NULL,
        camera_lat REAL NOT NULL, camera_lng REAL NOT NULL, heading REAL NOT NULL, fov REAL NOT NULL,
        observed TEXT, pitch REAL, PRIMARY KEY (batch, frame)
    );
    CREATE TABLE IF NOT EXISTS street_review_feedback (
        id INTEGER PRIMARY KEY, batch TEXT NOT NULL, frame INTEGER NOT NULL,
        action TEXT NOT NULL, literal TEXT, house_number TEXT, note TEXT NOT NULL, reviewed_at TEXT NOT NULL,
        FOREIGN KEY(batch, frame) REFERENCES street_review_frames(batch, frame)
    );
    CREATE TABLE IF NOT EXISTS street_review_plate_context (
        batch TEXT NOT NULL, frame INTEGER NOT NULL, box TEXT NOT NULL,
        PRIMARY KEY (batch, frame), FOREIGN KEY(batch, frame) REFERENCES street_review_frames(batch, frame)
    );
    CREATE TABLE IF NOT EXISTS street_review_capture_notes (
        batch TEXT NOT NULL, frame INTEGER NOT NULL, note TEXT NOT NULL,
        PRIMARY KEY (batch, frame), FOREIGN KEY(batch, frame) REFERENCES street_review_frames(batch, frame)
    );
    CREATE INDEX IF NOT EXISTS street_review_feedback_latest ON street_review_feedback(batch, frame, id);
    CREATE VIEW IF NOT EXISTS street_review_latest AS
        SELECT b.street, r.batch, r.frame, r.camera_lat, r.camera_lng, r.heading, r.fov, r.observed,
               f.action, f.literal, f.house_number, f.note, f.id AS revision, f.reviewed_at
        FROM street_review_frames r JOIN street_review_batches b ON b.id=r.batch
        LEFT JOIN street_review_feedback f ON f.id = (
            SELECT max(id) FROM street_review_feedback WHERE batch=r.batch AND frame=r.frame
        );
    CREATE VIEW IF NOT EXISTS confirmed_street_plates AS
        SELECT b.street, f.house_number, f.literal, f.batch, f.frame, f.reviewed_at
        FROM street_review_feedback f JOIN street_review_batches b ON b.id = f.batch
        WHERE f.action IN ('correct', 'missed') AND f.id = (
            SELECT max(id) FROM street_review_feedback WHERE batch=f.batch AND frame=f.frame
        );
"""


def has_frame_pitch(db):
    return any(column[1] == "pitch" for column in db.execute("PRAGMA table_info(street_review_frames)"))


def has_plate_context(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='street_review_plate_context'").fetchone() is not None


def connection(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(SCHEMA)
        if not has_frame_pitch(db):
            with db:
                db.execute("BEGIN IMMEDIATE")
                if not has_frame_pitch(db):
                    db.execute("ALTER TABLE street_review_frames ADD COLUMN pitch REAL")
    except Exception:
        db.close()
        raise
    return db


def media_folder(batch):
    return Path(gettempdir()) / "alamat-review-media" / batch


def review_url(batch):
    port = int(os.environ.get("ALAMAT_ADDRESS_PORT", "8101"))
    return f"http://127.0.0.1:{port}/alamat/street-review/{batch}.html"


def review_batch_links(path, batches):
    if not batches or not path.is_file():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='street_review_frames'").fetchone():
            return []
        placeholders = ",".join("?" for _ in batches)
        counts = dict(db.execute(f"""
            SELECT batch, count(*) FROM street_review_frames WHERE batch IN ({placeholders}) GROUP BY batch
        """, batches))
    return [{"batch": batch, "href": review_url(batch), "photoCount": counts[batch]}
            for batch in batches if batch in counts]


def frontage_point(camera, heading, street, road, footprints, other_roads, boundary, street_band, *, spread=3.):
    """Suggest the visible side of the street using one photograph's direction."""
    if road.distance(camera) > 8:
        return None
    offsets = (-spread, -spread / 2, 0, spread / 2, spread)
    sights = [ray({"point": camera, "heading": heading + offset}) for offset in offsets]
    centre = len(sights) // 2
    camera_zone = camera.buffer(1.)

    def location(point):
        if point is None or not 1.5 <= camera.distance(point) <= 18. or not boundary.covers(point):
            return None
        path, station, side = road_position(road, point)
        if not side or not 1. < station < path.length - 1. or not 3.5 <= path.distance(point) <= 16.:
            return None
        across = LineString([camera, point])
        if not clear_street_crossing(camera, across, road, path.interpolate(station)):
            return None
        if other_roads.intersects(across.difference(camera_zone)):
            return None
        a, b = path.interpolate(station - 1), path.interpolate(station + 1)
        cross = (b.x - a.x) * (point.y - camera.y) - (b.y - a.y) * (point.x - camera.x)
        if abs(cross) < .30 * a.distance(b) * across.length:
            return None
        return side

    def agrees(points):
        sides = [location(point) for point in points]
        return sides[centre] is not None and all(side == sides[centre] for side in sides) and all(
            points[centre].distance(point) <= 3. for point in points
        )

    hits = []
    for sight in sights:
        candidates = []
        for i, (owner, outline) in enumerate(footprints):
            if outline.intersects(sight):
                point = nearest_points(camera, outline.intersection(sight))[1]
                candidates.append((camera.distance(point), i, owner, point))
        hits.append(min(candidates, default=None))
    middle = hits[centre]
    if middle and middle[2] == street and all(hit and hit[1] == middle[1] for hit in hits):
        points = [hit[3] for hit in hits]
        if agrees(points):
            return points[centre], "outline"

    if not street_band.covers(camera):
        return None
    edge_points = []
    for sight, hit in zip(sights, hits, strict=True):
        crossings = street_band.boundary.intersection(sight)
        if crossings.is_empty:
            return None
        point = nearest_points(camera, crossings)[1]
        if road.distance(point) < STREET_SIDE_METERS - .15 or hit and hit[0] < camera.distance(point) - .15:
            return None
        edge_points.append(point)
    return (edge_points[centre], "street_side") if agrees(edge_points) else None


def review_frontage_locator(street):
    roads, outlines, _, boundary, _ = inventory()
    if street not in roads:
        return None
    paths = linemerge([shape(item["geometry"]) for item in roads[street]])
    if paths.geom_type == "LineString":
        paths = MultiLineString([paths])
    road, project, coordinate, _ = project_road(paths, [])

    def metres(geometry):
        return transform(geometry, project, interleaved=False)

    nearby = paths.buffer(.00035)
    footprints = [(owner, metres(outline)) for owner, items in outlines.items() for item in items
                  if (outline := shape(item["geometry"])).is_valid and outline.intersects(nearby)]
    other_roads = unary_union([metres(path) for name, items in roads.items() if name != street for item in items
                               if (path := shape(item["geometry"])).intersects(nearby)])
    limit = metres(boundary)
    capture_scope = limit.buffer(CAPTURE_SCOPE_METERS)
    street_band = road.buffer(STREET_SIDE_METERS, cap_style="flat")

    def locate(capture, heading, fov, plaque, pitch=None):
        camera = Point(*project(capture["lng"], capture["lat"]))
        if not capture_scope.covers(camera) or road.distance(camera) > CAPTURE_SCOPE_METERS:
            return None
        result = {"capturePoint": capture}
        if (type(heading) not in (int, float) or not isfinite(heading)
                or type(fov) not in (int, float) or not 5 <= fov <= 100
                or type(pitch) not in (int, float) or not -90 < pitch < 90):
            return result
        localized = valid_box(plaque)
        if not localized and fov > 55:
            return result
        pose = {"heading": heading, "pitch": pitch, "fov": fov}
        bounds = gate_pixels(plaque) if localized else (0, 0, SIZE, SIZE)
        heading, _ = image_ray(pose, *center(bounds))
        left, top, right, bottom = bounds
        bearings = [image_ray(pose, x, y)[0] for x in (left, right) for y in (top, bottom)]
        spread = max(3., max(abs((angle - heading + 180) % 360 - 180) for angle in bearings))
        if spread >= 90:
            return result
        target = frontage_point(camera, heading, street, road, footprints, other_roads, limit, street_band, spread=spread)
        if target:
            result["frontageEstimate"] = {"point": coordinate(target[0]), "source": target[1]}
        return result

    return locate


def register_batch(path, batch, street, items):
    if not re.fullmatch(r"[a-z0-9-]{1,80}", batch) or not items or not street.strip():
        raise ValueError("Invalid review batch.")
    contexts = []
    notes = []
    for item in items:
        pitch = item.get("pitch")
        if pitch is not None and (type(pitch) not in (int, float) or not -90 < pitch < 90):
            raise ValueError("Invalid review camera pitch.")
        if (note := item.get("captureNote")) is not None:
            if not isinstance(note, str):
                raise ValueError("Invalid review capture note.")
            notes.append((batch, item["number"], note))
        box = item.get("contextBox")
        if item.get("hasDetail") or box is not None:
            if (box is not None and not valid_box(box)) or not plate_text(item.get("ocr")):
                raise ValueError("Invalid review plate context.")
            contexts.append((batch, item["number"], json.dumps(box)))
    with closing(connection(path)) as db, db:
        db.execute("INSERT INTO street_review_batches (id, street) VALUES (?, ?)", (batch, street))
        db.executemany("""
            INSERT INTO street_review_frames (batch, frame, camera_lat, camera_lng, heading, fov, observed, pitch)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            (batch, item["number"], item["lat"], item["lng"], item["heading"], item["fov"], item.get("ocr"), item.get("pitch"))
            for item in items
        ))
        db.executemany("INSERT INTO street_review_plate_context VALUES (?, ?, ?)", contexts)
        db.executemany("INSERT INTO street_review_capture_notes VALUES (?, ?, ?)", notes)


def review_data(path, batch, frame=None):
    path = Path(path)
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='view' AND name='street_review_latest'").fetchone():
            return None
        row = db.execute("SELECT street FROM street_review_batches WHERE id=?", (batch,)).fetchone()
        if row is None:
            return None
        pitch = "frame.pitch" if has_frame_pitch(db) else "NULL"
        has_context = has_plate_context(db)
        context = "context.box" if has_context else "NULL"
        context_join = ("LEFT JOIN street_review_plate_context context ON context.batch=latest.batch AND context.frame=latest.frame"
                        if has_context else "")
        has_notes = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='street_review_capture_notes'").fetchone()
        note = "capture.note" if has_notes else "NULL"
        note_join = ("LEFT JOIN street_review_capture_notes capture ON capture.batch=latest.batch AND capture.frame=latest.frame"
                     if has_notes else "")
        frame_filter = "AND latest.frame=?" if frame is not None else ""
        params = (batch, frame) if frame is not None else (batch,)
        photos = db.execute(f"""
            SELECT latest.frame, latest.camera_lat AS lat, latest.camera_lng AS lng, latest.heading, latest.fov,
                   latest.observed, latest.action, latest.literal, latest.note, latest.revision,
                   {context} AS contextBox, {pitch} AS pitch, {note} AS captureNote
            FROM street_review_latest latest
            JOIN street_review_frames frame ON frame.batch=latest.batch AND frame.frame=latest.frame
            {context_join} {note_join}
            WHERE latest.batch=? {frame_filter} ORDER BY latest.frame
        """, params).fetchall()
    street = row["street"]
    results = []
    for photo in photos:
        item = dict(photo)
        if not item["captureNote"]:
            del item["captureNote"]
        context_box = item.pop("contextBox")
        if context_box:
            item.update(hasDetail=True, contextBox=json.loads(context_box))
        else:
            suggestion = demo_slash_suggestion(item["observed"], street)
            if suggestion:
                item.update(rawObserved=item["observed"], observed=suggestion)
        results.append(item)
    return {"batch": batch, "street": street, "photos": results}


def register_survey_batch(path, store, job, client):
    """Publish digest-verified previews from a completed survey's saved observations."""
    if not re.fullmatch(r"gs-[0-9a-f]{32}", job):
        raise ValueError("Invalid survey job ID.")
    record = store.get(job)
    if record["state"] != "complete":
        raise ValueError("Complete the survey before exporting its photo review.")
    street = json.loads(record["spec"]).get("street")
    if not street:
        raise ValueError("Export a street or selection job with a named street.")
    captures = {}
    for task in store.tasks(job):
        for shot in json.loads(task["work"]).get("shots", {}).values():
            read = shot["read"]
            if (plate := read.get("unassignedPlate")) and plate.get("contextDigest"):
                key = (plate["contextDigest"], read["digest"], tuple(plate["box"]))
                captures[key] = shot
    if not captures:
        raise ValueError("This survey has no recovered plaques with saved photo references.")

    folder = media_folder(job)
    existing = review_data(path, job)
    if existing and all((folder / f"{photo['frame']}{suffix}.jpg").is_file()
                        for photo in existing["photos"] for suffix in ("", "-detail")):
        return existing
    items = []
    folder.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=folder.parent, prefix=f".{job}-") as temporary:
        staging = Path(temporary)
        for number, shot in enumerate(captures.values(), 1):
            read = shot["read"]
            plate = read["unassignedPlate"]
            pose = read["firstPose"]
            wide = client.image(pose)
            if not wide or wide[1] != plate["contextDigest"]:
                raise ValueError(f"The original facade image for frame {number} is unavailable or changed.")
            bounds = normalized_box(wide[0], plate["contextBox"]) if plate["contextBox"] else None
            wide[0].save(staging / f"{number}.jpg", quality=95)

            detail = client.image(shot["pose"])
            if not detail or detail[1] != read["digest"]:
                raise ValueError(f"The original close-up for frame {number} is unavailable or changed.")
            photo = detail[0]
            left, top, right, bottom = plate["box"]
            pad = max(4, round((bottom - top) * .4))
            crop = (max(0, left - pad), max(0, top - pad), min(photo.width, right + pad), min(photo.height, bottom + pad))
            with photo.crop(crop) as image, image.resize((image.width * 3, image.height * 3)) as enlarged:
                enlarged.save(staging / f"{number}-detail.jpg", quality=95)
            items.append({"number": number, **pose["point"], "heading": pose["heading"], "fov": pose["fov"], "pitch": pose.get("pitch"),
                          "ocr": plate["literal"], "hasDetail": True, "contextBox": bounds})
        folder.mkdir(exist_ok=True)
        for image in staging.iterdir():
            image.replace(folder / image.name)
        if not existing:
            try:
                register_batch(path, job, street, items)
            except sqlite3.IntegrityError:
                if not review_data(path, job):
                    raise
    return review_data(path, job)


def save_feedback(path, payload):
    if not isinstance(payload, dict) or set(payload) != {"batch", "frame", "revision", "action", "literal", "note"}:
        raise ValueError("Invalid review feedback.")
    batch, frame, revision = (payload[k] for k in ("batch", "frame", "revision"))
    action, text, note = (payload[k] for k in ("action", "literal", "note"))
    if (not isinstance(batch, str) or type(frame) is not int or (revision is not None and type(revision) is not int)
            or not isinstance(action, str) or action not in ACTIONS or not isinstance(note, str) or len(note) > 1000
            or (text is not None and (not isinstance(text, str) or len(text) > 32))
            or (action == "other" and not note.strip())):
        raise ValueError("Invalid review feedback.")
    with closing(connection(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""
            SELECT street, observed, revision FROM street_review_latest WHERE batch=? AND frame=?
        """, (batch, frame)).fetchone()
        if row is None:
            raise ValueError("Review frame not found.")
        if row["revision"] != revision:
            return {"status": "stale"}
        literal = (row["observed"] if action == "correct" else text) if action in {"correct", "missed"} else None
        normalized = plate_text(literal)
        parsed = plate_number(normalized, row["street"]) if normalized else None
        if (action == "correct" and not normalized) or (action == "missed" and not parsed):
            return {"status": "invalid_number"}
        if action == "correct" and not parsed:
            action = "literal_only"
        if action == "missed":
            literal = normalized
        added = db.execute("""
            INSERT INTO street_review_feedback (batch, frame, action, literal, house_number, note, reviewed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (batch, frame, action, literal, parsed[0] if parsed else None, note.strip() if action != "pending" else "",
              datetime.now(UTC).isoformat(timespec="seconds")))
        return {"status": "saved", "revision": added.lastrowid, "literal": literal, "action": action}


if __name__ == "__main__":
    raise SystemExit("旧调查入口已退役，请使用 npm run addresses:server 和逐户调查工作台。")
