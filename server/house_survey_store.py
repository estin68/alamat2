"""SQLite checkpoints and immutable image files for the household survey."""

import json
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from functools import lru_cache
from hashlib import sha256
from math import cos, hypot, radians
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import time
from uuid import uuid4

from shapely import get_parts, union_all
from shapely.geometry import mapping, shape

from house_survey_geometry import MIN_HOUSE_AREA, SurveyGeometry, coordinate, position
from house_survey_google import SurveyError, compare_literal, plate_literal, readable_prefix, survey_tiles
from house_survey_lessons import (SCHEMA as LESSON_SCHEMA, bootstrap as queue_confirmed_lessons,
                                  settle_uses, snapshots as lesson_snapshots, sync_house)


HOME = Path(__file__).resolve().parents[1] / ".addresses"
EVIDENCE_URL = "/survey-evidence/"
ROOF_PLAN_VERSION = 3
LEASE_SECONDS = 85
RETRY_DELAYS = (2, 8, 25)
TRANSIENT = {"google_unavailable", "google_quota", "vision_unavailable"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS survey_runs (
    id TEXT PRIMARY KEY, nonce TEXT NOT NULL UNIQUE, spec TEXT NOT NULL, source TEXT NOT NULL,
    area TEXT NOT NULL, start TEXT NOT NULL, parent TEXT REFERENCES survey_runs(id),
    phase TEXT NOT NULL DEFAULT 'partition', state TEXT NOT NULL DEFAULT 'queued',
    problem TEXT, lease_owner TEXT, lease_until REAL, created REAL NOT NULL, updated REAL NOT NULL,
    gaps TEXT NOT NULL DEFAULT '[]', obstacles TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS survey_run_queue ON survey_runs(state, created);
CREATE TABLE IF NOT EXISTS survey_tiles (
    run TEXT NOT NULL REFERENCES survey_runs(id), seq INTEGER NOT NULL, proposals TEXT NOT NULL, PRIMARY KEY(run,seq)
);
CREATE TABLE IF NOT EXISTS survey_frontage_checks (
    run TEXT NOT NULL REFERENCES survey_runs(id), row_key TEXT NOT NULL,
    targets TEXT NOT NULL, PRIMARY KEY(run,row_key)
);
CREATE TABLE IF NOT EXISTS survey_census_segments (
    run TEXT NOT NULL REFERENCES survey_runs(id), id TEXT NOT NULL, core TEXT NOT NULL, result TEXT,
    PRIMARY KEY(run,id)
);
CREATE TABLE IF NOT EXISTS survey_census_initial (
    run TEXT NOT NULL, id TEXT NOT NULL, inventory TEXT NOT NULL, views TEXT NOT NULL,
    PRIMARY KEY(run,id), FOREIGN KEY(run,id) REFERENCES survey_census_segments(run,id)
);
CREATE TABLE IF NOT EXISTS survey_roof_checks (
    run TEXT NOT NULL REFERENCES survey_runs(id), id TEXT NOT NULL, inventory TEXT NOT NULL, views TEXT NOT NULL,
    PRIMARY KEY(run,id)
);
CREATE TABLE IF NOT EXISTS survey_roof_inputs (
    run TEXT PRIMARY KEY REFERENCES survey_runs(id), source_run TEXT NOT NULL REFERENCES survey_runs(id)
);
CREATE TABLE IF NOT EXISTS survey_roof_plans (
    run TEXT PRIMARY KEY REFERENCES survey_runs(id), summary TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS survey_census_frames (
    run TEXT NOT NULL REFERENCES survey_runs(id), pose TEXT NOT NULL, digest TEXT,
    PRIMARY KEY(run,pose)
);
CREATE TABLE IF NOT EXISTS survey_census_usage (
    run TEXT NOT NULL REFERENCES survey_runs(id), kind TEXT NOT NULL, model TEXT NOT NULL,
    requests INTEGER NOT NULL, input_tokens INTEGER NOT NULL, cached_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
    PRIMARY KEY(run,kind,model)
);
CREATE TABLE IF NOT EXISTS survey_houses (
    run TEXT NOT NULL REFERENCES survey_runs(id), id TEXT NOT NULL, seq INTEGER NOT NULL, target TEXT NOT NULL,
    capture_done INTEGER NOT NULL DEFAULT 0, read_done INTEGER NOT NULL DEFAULT 0,
    entrance TEXT, result TEXT, PRIMARY KEY(run,id), UNIQUE(run,seq)
);
CREATE TABLE IF NOT EXISTS survey_shots (
    run TEXT NOT NULL, house TEXT NOT NULL, seq INTEGER NOT NULL CHECK (seq BETWEEN 1 AND 3),
    role TEXT NOT NULL, pose TEXT, search TEXT, state TEXT NOT NULL DEFAULT 'planned', scanned REAL,
    filename TEXT, digest TEXT, openings TEXT, reading TEXT,
    PRIMARY KEY(run,house,seq), FOREIGN KEY(run,house) REFERENCES survey_houses(run,id)
);
CREATE TABLE IF NOT EXISTS survey_reviews (
    id INTEGER PRIMARY KEY, run TEXT NOT NULL, house TEXT NOT NULL, record TEXT NOT NULL, created REAL NOT NULL,
    FOREIGN KEY(run,house) REFERENCES survey_houses(run,id)
);
CREATE INDEX IF NOT EXISTS survey_review_order ON survey_reviews(run,house,id);
CREATE TABLE IF NOT EXISTS survey_replay_reviews (
    registry TEXT NOT NULL, slot TEXT NOT NULL, record TEXT NOT NULL,
    updated REAL NOT NULL, PRIMARY KEY(registry,slot)
);
CREATE TABLE IF NOT EXISTS survey_replay_rechecks (
    registry TEXT NOT NULL, slot TEXT NOT NULL, record TEXT NOT NULL,
    updated REAL NOT NULL, PRIMARY KEY(registry,slot)
);
CREATE TABLE IF NOT EXISTS survey_requests (
    run TEXT NOT NULL REFERENCES survey_runs(id), kind TEXT NOT NULL, count INTEGER NOT NULL, PRIMARY KEY(run,kind)
);
CREATE TABLE IF NOT EXISTS survey_outlines (
    run TEXT NOT NULL REFERENCES survey_runs(id), house TEXT NOT NULL, version INTEGER NOT NULL,
    target TEXT NOT NULL, PRIMARY KEY(run,house,version)
);
CREATE TABLE IF NOT EXISTS survey_edits (
    nonce TEXT PRIMARY KEY, run TEXT NOT NULL REFERENCES survey_runs(id), spec TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS survey_registry_evidence (
    registry TEXT NOT NULL, address_id TEXT NOT NULL, verification TEXT NOT NULL, PRIMARY KEY(registry,address_id)
);
CREATE TABLE IF NOT EXISTS survey_previews (
    nonce TEXT PRIMARY KEY, cancelled INTEGER NOT NULL CHECK(cancelled IN (0,1))
);
CREATE TABLE IF NOT EXISTS survey_policy (
    id INTEGER PRIMARY KEY CHECK(id=1), attempt_limit INTEGER NOT NULL CHECK(attempt_limit IN (2,3))
);
INSERT OR IGNORE INTO survey_policy VALUES(1,3);
CREATE TABLE IF NOT EXISTS survey_inspections (
    run TEXT NOT NULL, house TEXT NOT NULL, state TEXT NOT NULL, PRIMARY KEY(run,house),
    FOREIGN KEY(run,house) REFERENCES survey_houses(run,id)
);
CREATE TABLE IF NOT EXISTS survey_camera_steps (
    id INTEGER PRIMARY KEY, run TEXT NOT NULL, house TEXT NOT NULL, attempt INTEGER NOT NULL, scope TEXT NOT NULL,
    epoch TEXT NOT NULL, repair INTEGER NOT NULL, model TEXT NOT NULL, requested TEXT NOT NULL, result TEXT NOT NULL,
    FOREIGN KEY(run,house) REFERENCES survey_houses(run,id)
);
CREATE INDEX IF NOT EXISTS survey_camera_step_order ON survey_camera_steps(run,house,attempt,scope,id);
CREATE TABLE IF NOT EXISTS survey_camera_events (
    id INTEGER PRIMARY KEY, run TEXT NOT NULL, house TEXT NOT NULL, call_id TEXT NOT NULL,
    kind TEXT NOT NULL, detail TEXT NOT NULL, UNIQUE(run,house,call_id,kind),
    FOREIGN KEY(run,house) REFERENCES survey_houses(run,id)
);
CREATE TABLE IF NOT EXISTS survey_camera_activity (
    run TEXT PRIMARY KEY, house TEXT NOT NULL, lease TEXT NOT NULL, action TEXT NOT NULL, tool_call TEXT,
    FOREIGN KEY(run,house) REFERENCES survey_houses(run,id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS survey_house_usage (
    run TEXT NOT NULL, house TEXT NOT NULL, kind TEXT NOT NULL, model TEXT NOT NULL,
    requests INTEGER NOT NULL, input_tokens INTEGER NOT NULL, cached_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
    PRIMARY KEY(run,house,kind,model), FOREIGN KEY(run,house) REFERENCES survey_houses(run,id)
);
CREATE TABLE IF NOT EXISTS survey_camera_lessons (
    id INTEGER PRIMARY KEY, run TEXT NOT NULL, house TEXT NOT NULL, seq INTEGER NOT NULL,
    surface TEXT NOT NULL, cue TEXT NOT NULL, method TEXT NOT NULL, digest TEXT NOT NULL,
    UNIQUE(run,house,seq), FOREIGN KEY(run,house) REFERENCES survey_houses(run,id)
);
CREATE TABLE IF NOT EXISTS survey_prediction_batches (
    run TEXT NOT NULL REFERENCES survey_runs(id), id TEXT NOT NULL, created REAL NOT NULL, finished REAL,
    PRIMARY KEY(run,id)
);
CREATE UNIQUE INDEX IF NOT EXISTS survey_active_prediction_batch ON survey_prediction_batches(run) WHERE finished IS NULL;
CREATE TABLE IF NOT EXISTS survey_prediction_checks (
    run TEXT NOT NULL, batch TEXT NOT NULL, house TEXT NOT NULL, expected TEXT NOT NULL, prediction TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', stage TEXT NOT NULL DEFAULT '{}', revision INTEGER NOT NULL DEFAULT 0,
    evidence TEXT NOT NULL DEFAULT '[]', observed TEXT, reason TEXT, updated REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(run,batch,house), FOREIGN KEY(run,batch) REFERENCES survey_prediction_batches(run,id),
    FOREIGN KEY(run,house) REFERENCES survey_houses(run,id)
);
CREATE TABLE IF NOT EXISTS survey_prediction_recoveries (
    run TEXT NOT NULL, batch TEXT NOT NULL, house TEXT NOT NULL, reader INTEGER NOT NULL,
    previous TEXT NOT NULL, frames TEXT NOT NULL, created REAL NOT NULL, PRIMARY KEY(run,batch,house,reader),
    FOREIGN KEY(run,batch,house) REFERENCES survey_prediction_checks(run,batch,house)
);
"""


class Interrupted(RuntimeError):
    """A pause or another worker has fenced this dispatch."""


def database_path():
    return Path(os.environ.get("ALAMAT_HOUSE_SURVEY_DB") or HOME / "house-surveys-v2.sqlite3")


def evidence_path():
    return Path(os.environ.get("ALAMAT_HOUSE_SURVEY_EVIDENCE_DIR") or HOME / "house-surveys" / "evidence")


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def parsed(value):
    return json.loads(value) if value is not None else None


def distance_metres(first, second):
    lon_scale = cos(radians((first["lat"] + second["lat"]) / 2))
    return 111_320 * hypot((first["lng"] - second["lng"]) * lon_scale, first["lat"] - second["lat"])


def verified_prefix(result):
    if (result and result.get("reason") == "partial_plate" and result.get("ownershipVerified")
            and result.get("readsAgreed")):
        return readable_prefix(result.get("visiblePrefix"))
    return None


def effective_result(house):
    result, entrance = house["result"] or {}, house["entrance"] or {}
    reviews = house["reviews"]
    plate_review = next((r for r in reversed(reviews) if r["action"] != "located"), None)
    if (plate_review and plate_review["action"] == "unreadable" and
            plate_review.get("at", 0) < result.get("predictionVerifiedAt", 0)):
        plate_review = None
    literal = plate_review.get("literal") if plate_review else result.get("plate")
    reason = result.get("reason")
    if plate_review:
        reason = {"correct": "confirmed", "corrected": "confirmed", "rejected": "wrong_house",
                  "unreadable": plate_review.get("reason") or "unreadable"}[plate_review["action"]]
    primary, surface, location_status = entrance.get("primary"), None, entrance.get("status", "unlocated")
    for review in reviews:
        if review["action"] == "rejected":
            primary, surface, location_status = None, None, "unlocated"
        if review.get("point"):
            primary, surface, location_status = review["point"], review["surface"], "verified"
    effective = {"plate": literal, "reason": reason, "primary": primary, "surface": surface,
                 "entranceStatus": location_status, "plateStatus": "pending" if not house["readDone"] else
                 "confirmed" if literal else "unresolved", "reviewStatus": reviews[-1]["action"] if reviews else "pending"}
    if not plate_review and not literal and (prefix := verified_prefix(result)):
        effective["visiblePrefix"] = prefix
    return effective


def clipped_polygon(area, polygon):
    if polygon.geom_type in ("Polygon", "MultiPolygon") and not polygon.is_empty and area.covers(polygon):
        return polygon
    inside = polygon.intersection(area)
    if not inside.is_empty and inside.geom_type in ("Polygon", "MultiPolygon"):
        return inside
    parts = [p for p in get_parts(inside) if p.geom_type in ("Polygon", "MultiPolygon") and not p.is_empty]
    return union_all(parts) if parts else None


def gap_inside_selection(geo, gap):
    original = shape(gap["geometry"])
    inside = clipped_polygon(geo.area, original)
    if inside is original:
        return gap
    if inside is None or (gap["issue"] != "satellite_gap" and geo.local(inside).area < MIN_HOUSE_AREA):
        return None
    item = {**gap, "geometry": mapping(inside)}
    if item.get("anchor") and not inside.covers(position(item["anchor"])):
        item["anchor"] = coordinate(inside.representative_point())
    return item


@lru_cache(maxsize=4)
def mapped_gaps(area_json, gaps_json):
    gaps = parsed(gaps_json)
    if not gaps:
        return []
    geo = SurveyGeometry(shape(parsed(area_json)))
    return [visible for gap in gaps if (visible := gap_inside_selection(geo, gap)) is not None]


@lru_cache(maxsize=4)
def partition_preview(source, area_json, start_json, checkpoints):
    """Map the committed tile data without publishing or numbering survey houses."""
    area = shape(parsed(area_json))
    tiles = survey_tiles(area) if source == "google" else []
    saved = {index for index, _ in checkpoints}
    next_tile = next((tile for index, tile in enumerate(tiles) if index not in saved), None)
    proposals = [{**item, "id": f"draft-{seq}-{index}"} for seq, data in checkpoints
                 for index, item in enumerate(parsed(data))]
    outlines = []
    if proposals:
        geo = SurveyGeometry(area)
        homes, gaps, _ = geo.plan(proposals, parsed(start_json))
        for item in homes:
            inside = clipped_polygon(area, shape(item["geometry"]))
            if inside is not None:
                outlines.append({"id": item["id"], "geometry": mapping(inside), "issue": None})
        for gap in gaps:
            visible = gap_inside_selection(geo, gap)
            if visible is not None:
                outlines.append({"id": gap["id"], "geometry": visible["geometry"], "issue": gap["issue"]})
    next_area = clipped_polygon(area, next_tile.core()) if next_tile else None
    return {"total": len(tiles) or None, "nextArea": mapping(next_area) if next_area is not None else None,
            "outlines": outlines}


def atomic_bytes(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temp = Path(file.name)
        try:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            file.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def copy_database(source, destination):
    """Publish a complete SQLite snapshot, including committed WAL pages, without replacing another worker's copy."""
    if not source.is_file() or destination.exists():
        return
    with NamedTemporaryFile(dir=destination.parent, delete=False) as temporary:
        name = Path(temporary.name)
    try:
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as old, closing(sqlite3.connect(name)) as new:
            old.backup(new)
            new.execute("PRAGMA journal_mode=DELETE")
        try:
            os.link(name, destination)
        except FileExistsError:
            pass
    finally:
        name.unlink(missing_ok=True)


class SurveyStore:
    def __init__(self, database=None, evidence=None):
        self.path = Path(database or database_path())
        self.evidence = Path(evidence or evidence_path())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        default_location = self.path == HOME / "house-surveys-v2.sqlite3"
        if default_location:
            copy_database(HOME / "house-surveys.sqlite3", self.path)
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > 6:
                raise RuntimeError("The survey database needs a newer version of this service.")
            if version < 2 and not default_location and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='survey_runs'").fetchone():
                copy_database(self.path, self.path.with_suffix(".v1.sqlite3"))
            db.executescript(SCHEMA + LESSON_SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            if db.execute("PRAGMA user_version").fetchone()[0] < 2:
                # The copied v1 database or its in-place backup retains the original demo campaigns.
                for table in ("survey_reviews", "survey_shots", "survey_houses", "survey_tiles", "survey_requests"):
                    db.execute(f"DELETE FROM {table} WHERE run IN (SELECT id FROM survey_runs WHERE source<>'google')")
                db.execute("DELETE FROM survey_runs WHERE source<>'google'")
                db.execute("ALTER TABLE survey_runs ADD COLUMN outline_epoch INTEGER NOT NULL DEFAULT 1")
                db.execute("ALTER TABLE survey_runs ADD COLUMN attempt_limit INTEGER NOT NULL DEFAULT 3")
                db.execute("ALTER TABLE survey_shots ADD COLUMN outline_version INTEGER NOT NULL DEFAULT 1")
                db.execute("ALTER TABLE survey_shots ADD COLUMN trigger_reason TEXT")
                db.execute("INSERT INTO survey_outlines SELECT run,id,1,target FROM survey_houses")
                db.execute("""INSERT OR IGNORE INTO survey_outlines SELECT r.id,json_extract(g.value,'$.id'),1,g.value
                              FROM survey_runs r, json_each(r.gaps) g WHERE json_extract(g.value,'$.id') IS NOT NULL""")
                if default_location:
                    from address_resolver import registry_path
                    archive = HOME / "house-surveys" / "archive"
                    archive.mkdir(parents=True, exist_ok=True)
                    copy_database(HOME / "google-survey.sqlite3", archive / "google-survey.sqlite3")
                    registry = registry_path()
                    if registry.is_file():
                        with closing(sqlite3.connect(registry.resolve().as_uri() + "?mode=ro", uri=True)) as prior:
                            if prior.execute("SELECT 1 FROM sqlite_master WHERE name='addresses'").fetchone():
                                db.executemany("INSERT INTO survey_registry_evidence VALUES(?,?,?)",
                                    ((str(registry.resolve()), identity, proof) for identity, proof in prior.execute(
                                     "SELECT id,verification FROM addresses WHERE json_type(verification,'$.surveyProof')='object'")))
                db.execute("PRAGMA user_version=2")
            if db.execute("PRAGMA user_version").fetchone()[0] < 3:
                db.execute("ALTER TABLE survey_runs ADD COLUMN adaptive_stage INTEGER NOT NULL DEFAULT 0")
                db.execute("ALTER TABLE survey_runs ADD COLUMN retries INTEGER NOT NULL DEFAULT 0")
                db.execute("ALTER TABLE survey_runs ADD COLUMN retry_after REAL NOT NULL DEFAULT 0")
                db.execute("ALTER TABLE survey_shots RENAME TO survey_shots_v2")
                db.execute("""CREATE TABLE survey_shots (
                    run TEXT NOT NULL, house TEXT NOT NULL, seq INTEGER NOT NULL CHECK (seq > 0),
                    role TEXT NOT NULL, pose TEXT, search TEXT, state TEXT NOT NULL DEFAULT 'planned',
                    scanned REAL, filename TEXT, digest TEXT, openings TEXT, reading TEXT,
                    outline_version INTEGER NOT NULL DEFAULT 1, trigger_reason TEXT,
                    PRIMARY KEY(run,house,seq), FOREIGN KEY(run,house) REFERENCES survey_houses(run,id)
                )""")
                db.execute("INSERT INTO survey_shots SELECT * FROM survey_shots_v2")
                db.execute("DROP TABLE survey_shots_v2")
                db.execute("PRAGMA user_version=3")
            if db.execute("PRAGMA user_version").fetchone()[0] < 4:
                db.execute("ALTER TABLE survey_runs ADD COLUMN read_round INTEGER NOT NULL DEFAULT 0")
                db.execute("ALTER TABLE survey_houses ADD COLUMN gate_result TEXT")
                db.execute("PRAGMA user_version=4")
            if db.execute("PRAGMA user_version").fetchone()[0] < 6:
                # Older clients cancelled completed previews on navigation. Only saved
                # plans have advanced to capture while still carrying a preview intent.
                db.execute("""UPDATE survey_runs SET state='outlined'
                              WHERE phase='capture' AND state='cancelled' AND EXISTS (
                                SELECT 1 FROM survey_previews p WHERE p.nonce=survey_runs.nonce AND p.cancelled=1)""")
                db.execute("""UPDATE survey_previews SET cancelled=0 WHERE cancelled=1 AND EXISTS (
                                SELECT 1 FROM survey_runs r WHERE r.nonce=survey_previews.nonce
                                AND r.phase='capture' AND r.state='outlined')""")
                db.execute("PRAGMA user_version=6")
            queue_confirmed_lessons(db)
            db.commit()

    def connect(self):
        db = sqlite3.connect(self.path, timeout=8)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @contextmanager
    def write(self, run=None, owner=None, *, running=False):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if owner:
                row = self.run_row(db, run)
                if row["lease_owner"] != owner or (running and row["state"] != "running"):
                    raise Interrupted
            yield db

    @staticmethod
    def run_row(db, run):
        row = db.execute("SELECT * FROM survey_runs WHERE id=?", (run,)).fetchone()
        if row is None:
            raise SurveyError("unknown_survey", "Survey not found.", 404)
        return row

    @staticmethod
    def save_plan(db, run, plan):
        houses, gaps, obstacles = plan
        SurveyStore.save_outlines(db, run, [*houses, *gaps])
        db.executemany("INSERT INTO survey_houses (run,id,seq,target) VALUES (?,?,?,?)",
                       ((run, home["id"], n, encode(home)) for n, home in enumerate(houses, 1)))
        db.execute("""UPDATE survey_runs SET phase='capture', gaps=?, obstacles=?, updated=?,
                      state=CASE WHEN EXISTS (SELECT 1 FROM survey_previews p WHERE p.nonce=survey_runs.nonce)
                                 THEN 'outlined' ELSE state END WHERE id=?""",
                   (encode(gaps), encode(obstacles), time(), run))

    @staticmethod
    def save_outlines(db, run, outlines):
        db.executemany("INSERT INTO survey_outlines VALUES (?,?,?,?)",
                       ((run, item["id"], item.get("outlineVersion", 1), encode(item)) for item in outlines))

    def create(self, nonce, source, area, start, *, parent=None, plan=None, revision=None, preview=False,
               retry_preview=False, reuse_verified=False, upgrade_roofs=False):
        signature = encode({"source": source, "area": area, "start": start, "parent": parent, "revision": revision})
        with self.write() as db:
            intent = db.execute("SELECT cancelled FROM survey_previews WHERE nonce=?", (nonce,)).fetchone()
            if intent and intent["cancelled"]:
                raise SurveyError("preview_cancelled", "The area was canceled. Draw it again.", 409)
            existing = db.execute("SELECT id, spec FROM survey_runs WHERE nonce=?", (nonce,)).fetchone()
            if existing is not None:
                if existing["spec"] != signature:
                    raise SurveyError("request_conflict", "The submitted area has changed. Submit it again.", 409)
                if intent and upgrade_roofs:
                    # Only a user reopening a still-untouched draft can upgrade its geometry.
                    db.execute("""UPDATE survey_runs SET state='queued',phase='partition',updated=?
                        WHERE id=? AND state='outlined' AND parent IS NULL
                        AND NOT EXISTS (SELECT 1 FROM survey_roof_plans WHERE run=survey_runs.id
                            AND coalesce(json_extract(summary,'$.version'), 0) >= ?)
                        AND EXISTS (SELECT 1 FROM survey_census_segments WHERE run=survey_runs.id AND result IS NOT NULL)
                        AND NOT EXISTS (SELECT 1 FROM survey_edits WHERE run=survey_runs.id)
                        AND NOT EXISTS (SELECT 1 FROM survey_shots WHERE run=survey_runs.id)
                        AND NOT EXISTS (SELECT 1 FROM survey_reviews WHERE run=survey_runs.id)
                        AND NOT EXISTS (SELECT 1 FROM survey_houses WHERE run=survey_runs.id
                            AND (capture_done OR read_done OR result IS NOT NULL OR gate_result IS NOT NULL))""",
                        (time(), existing["id"], ROOF_PLAN_VERSION))
                if intent and not preview:
                    db.execute("DELETE FROM survey_previews WHERE nonce=?", (nonce,))
                    db.execute("""UPDATE survey_runs SET state='queued', problem=NULL, retries=0, retry_after=0, updated=?
                                  WHERE id=? AND state IN ('outlined','paused')""", (time(), existing["id"]))
                elif intent and retry_preview:
                    db.execute("""UPDATE survey_runs SET state='queued', problem=NULL, retries=0, retry_after=0, updated=?
                                  WHERE id=? AND state='paused'""", (time(), existing["id"]))
                return existing["id"]
            if parent and revision and revision.get("mode") == "rerun" and self.run_row(db, parent)["state"] != "completed":
                raise SurveyError("survey_active", "Wait for the current survey to finish before rerunning it.", 409)
            run = "hs-" + uuid4().hex
            now = time()
            if preview:
                db.execute("INSERT INTO survey_previews VALUES (?,0)", (nonce,))
            db.execute("""INSERT INTO survey_runs (id,nonce,spec,source,area,start,parent,created,updated,attempt_limit)
                          VALUES (?,?,?,?,?,?,?,?,?,(SELECT attempt_limit FROM survey_policy WHERE id=1))""",
                       (run, nonce, signature, source, encode(area), encode(start), parent, now, now))
            if preview and upgrade_roofs and plan is None:
                # A previous survey may already contain door photos. Reuse its observations
                # for a fresh outline preview without modifying the original survey.
                previous = db.execute("""SELECT r.id FROM survey_runs r WHERE r.id!=? AND r.source=?
                    AND r.area=? AND r.phase!='partition'
                    AND EXISTS (SELECT 1 FROM survey_census_segments c WHERE c.run=r.id AND c.result IS NOT NULL)
                    AND NOT EXISTS (SELECT 1 FROM survey_roof_plans p WHERE p.run=r.id)
                    AND NOT EXISTS (SELECT 1 FROM survey_edits e WHERE e.run=r.id)
                    ORDER BY r.created DESC LIMIT 1""", (run, source, encode(area))).fetchone()
                if previous:
                    db.execute("INSERT INTO survey_roof_inputs VALUES (?,?)", (run, previous["id"]))
                    db.execute("INSERT INTO survey_tiles SELECT ?,seq,proposals FROM survey_tiles WHERE run=?",
                               (run, previous["id"]))
            if plan is not None:
                self.save_plan(db, run, plan)
                if parent and reuse_verified:
                    self._reuse_verified_reads(db, run, parent)
        return run

    def _reuse_verified_reads(self, db, run, parent):
        homes = db.execute("""SELECT old.* FROM survey_houses old JOIN survey_houses new
                ON new.run=? AND new.id=old.id AND new.target=old.target
                WHERE old.run=? AND old.capture_done=1 AND old.read_done=1 AND old.gate_result IS NOT NULL
                ORDER BY new.seq""", (run, parent)).fetchall()
        reviews = {}
        for row in db.execute("SELECT house,record,created FROM survey_reviews WHERE run=? ORDER BY id", (parent,)):
            reviews.setdefault(row["house"], []).append({**parsed(row["record"]), "at": row["created"]})
        for home in homes:
            result = parsed(home["result"]) or {}
            history = reviews.get(home["id"], [])
            decision = next((entry for entry in reversed(history) if entry["action"] != "located"), None)
            effective = effective_result({"result": result, "entrance": parsed(home["entrance"]),
                                          "readDone": True, "reviews": history})
            manual = (decision if decision and decision["action"] in ("correct", "corrected")
                      and decision.get("literal") and effective["plate"] == decision["literal"] else None)
            if not (manual or effective.get("visiblePrefix") or
                    (effective["plate"] and result.get("reason") == "confirmed"
                     and result.get("ownershipVerified") and result.get("readsAgreed"))):
                continue
            shots = db.execute("SELECT * FROM survey_shots WHERE run=? AND house=? ORDER BY seq",
                               (parent, home["id"])).fetchall()
            version = parsed(home["target"]).get("outlineVersion", 1)
            evidence = self._read_evidence_for_rerun(parent, shots, result, version, manual=manual)
            if evidence is None:
                continue
            for file, raw in evidence.items():
                atomic_bytes(self.evidence / run / file, raw)
            db.execute("""INSERT INTO survey_shots
                       (run,house,seq,role,pose,search,state,scanned,filename,digest,openings,reading,outline_version,trigger_reason)
                       SELECT ?,house,seq,role,pose,search,state,scanned,filename,digest,openings,reading,outline_version,trigger_reason
                       FROM survey_shots WHERE run=? AND house=?""", (run, parent, home["id"]))
            if history:
                db.execute("""INSERT INTO survey_reviews (run,house,record,created)
                              SELECT ?,house,record,created FROM survey_reviews WHERE run=? AND house=? ORDER BY id""",
                           (run, parent, home["id"]))
            result["reusedFrom"] = parent
            result.pop("prediction", None)
            db.execute("""UPDATE survey_houses SET capture_done=1,read_done=1,entrance=?,gate_result=?,result=?
                          WHERE run=? AND id=?""", (home["entrance"], home["gate_result"], encode(result), run, home["id"]))

    def _read_evidence_for_rerun(self, parent, shots, result, version, *, manual=None):
        evidence = {}
        proof = False
        attempt = (manual or result).get("attempt")
        for shot in shots:
            if not shot["filename"]:
                continue
            raw = self.photo(parent, shot["filename"], digest=shot["digest"])
            if raw is None:
                return None
            evidence[Path("photos") / shot["filename"]] = raw
            zoom = (parsed(shot["reading"]) or {}).get("zoom") or {}
            if name := zoom.get("filename"):
                crop = self.zoom_photo(parent, name)
                if crop is None or sha256(crop).hexdigest() != zoom.get("digest"):
                    return None
                evidence[Path("zoom") / name] = crop
            if digest := (zoom.get("detail") or {}).get("sha256"):
                detail = self.frontage_photo(parent, digest)
                if detail is None:
                    return None
                evidence[Path("frontage") / digest] = detail
            if shot["seq"] == attempt and shot["outline_version"] == version:
                field = "literal" if result.get("reason") == "confirmed" else "visiblePrefix"
                value = result.get("plate") if field == "literal" else verified_prefix(result)
                proof = bool(manual or (zoom.get("filename") and zoom.get("sourceDigest") == shot["digest"]
                            and zoom.get("reason") == result["reason"] and zoom.get(field) == value))
        return evidence if proof else None

    def cancel_preview(self, nonce):
        with self.write() as db:
            current = db.execute("""SELECT r.phase, p.cancelled FROM survey_runs r
                                    LEFT JOIN survey_previews p ON p.nonce=r.nonce WHERE r.nonce=?""", (nonce,)).fetchone()
            if current and (current["phase"] != "partition" or current["cancelled"] is None):
                return False
            # Record cancellation even if the preview request has not reached this transaction yet.
            db.execute("""INSERT INTO survey_previews VALUES (?,1)
                          ON CONFLICT(nonce) DO UPDATE SET cancelled=1""", (nonce,))
            db.execute("""UPDATE survey_runs SET state='cancelled', updated=?, problem=NULL, lease_owner=NULL, lease_until=NULL
                          WHERE nonce=? AND state<>'cancelled'""", (time(), nonce))
        return True

    def claim(self, source=None):
        now, owner = time(), uuid4().hex
        with self.write() as db:
            row = db.execute("""
                SELECT r.* FROM survey_runs r WHERE state IN ('queued','running') AND (? IS NULL OR source=?)
                AND retry_after<=? AND (lease_until IS NULL OR lease_until < ?) AND (parent IS NULL OR EXISTS
                    (SELECT 1 FROM survey_runs p WHERE p.id=r.parent AND p.state='completed'))
                ORDER BY updated, created LIMIT 1
                """, (source, source, now, now)).fetchone()
            if row is not None:
                db.execute("UPDATE survey_runs SET state='running', lease_owner=?, lease_until=? WHERE id=?",
                           (owner, now + LEASE_SECONDS, row["id"]))
                return row, owner
        return None, None

    def dispatch(self, run, owner, kind, *, house=None):
        with self.write(run, owner, running=True) as db:
            if kind in ("plate", "plate_crop", "plate_agent", "camera_repair", "plate_focus", "plate_ownership") and self.run_row(db, run)["phase"] != "read":
                raise RuntimeError("OCR cannot run before the complete first pass")
            db.execute("INSERT INTO survey_requests VALUES (?,?,1) ON CONFLICT(run,kind) DO UPDATE SET count=count+1", (run, kind))
            db.execute("UPDATE survey_runs SET lease_until=? WHERE id=?", (time() + LEASE_SECONDS, run))
            if house:
                self._set_camera_activity(db, run, owner, house, kind)

    @staticmethod
    def _set_camera_activity(db, run, owner, house, action, *, tool_call=None):
        db.execute("""INSERT INTO survey_camera_activity
            SELECT ?,?,?,?,? WHERE EXISTS (SELECT 1 FROM survey_houses WHERE run=? AND id=?)
            ON CONFLICT(run) DO UPDATE SET house=excluded.house, lease=excluded.lease,
            action=excluded.action, tool_call=excluded.tool_call
            WHERE survey_camera_activity.lease<>excluded.lease
                OR survey_camera_activity.tool_call IS NULL OR excluded.tool_call IS NOT NULL""",
                   (run, house, owner, action, tool_call, run, house))

    def release(self, run, owner, *, problem=None, done=False):
        with self.write() as db:
            if problem:
                row = self.run_row(db, run)
                retries = row["retries"]
                retry = row["source"] == "google" and problem["code"] in TRANSIENT and retries < len(RETRY_DELAYS)
                deadline = time() + RETRY_DELAYS[retries] if retry else 0
                db.execute("""UPDATE survey_runs SET state=?,problem=?,updated=?,retries=?,retry_after=?,
                              lease_owner=NULL,lease_until=NULL WHERE id=? AND lease_owner=? AND state='running'""",
                           ("queued" if retry else "paused", encode({**problem, "retryAt": deadline}) if retry else encode(problem),
                            time(), retries + 1, deadline, run, owner))
                return
            db.execute("UPDATE survey_runs SET retries=0,retry_after=0,problem=NULL WHERE id=? AND lease_owner=? AND state='running'",
                       (run, owner))
            if done:
                db.execute("""UPDATE survey_runs SET state='completed', phase='complete', updated=?, lease_owner=NULL, lease_until=NULL
                              WHERE id=? AND lease_owner=? AND state='running'""", (time(), run, owner))
            db.execute("UPDATE survey_runs SET lease_owner=NULL, lease_until=NULL, updated=? WHERE id=? AND lease_owner=?",
                       (time(), run, owner))

    def control(self, run, action):
        with self.write() as db:
            row = self.run_row(db, run)
            if action == "pause" and row["state"] in ("queued", "running"):
                db.execute("UPDATE survey_runs SET state='paused', problem=NULL, updated=? WHERE id=?", (time(), run))
            elif action == "resume" and row["state"] == "paused":
                db.execute("UPDATE survey_runs SET state='queued',problem=NULL,retries=0,retry_after=0,updated=? WHERE id=?", (time(), run))

    def begin_rounds(self, run, owner):
        with self.write(run, owner, running=True) as db:
            db.execute("UPDATE survey_runs SET adaptive_stage=1,read_round=1 WHERE id=?", (run,))

    def finish_gate(self, run, owner, house, result, entrance):
        with self.write(run, owner, running=True) as db:
            db.execute("""UPDATE survey_houses SET gate_result=?,entrance=COALESCE(?,entrance),
                          result=CASE WHEN read_done=1 THEN result ELSE ? END WHERE run=? AND id=?""",
                       (encode(result), encode(entrance) if entrance else None, encode(result), run, house))
            settle_uses(db, run, house, "unverified", result.get("reason"))

    def begin_second_round(self, run, owner):
        with self.write(run, owner, running=True) as db:
            if db.execute("SELECT 1 FROM survey_houses WHERE run=? AND gate_result IS NULL", (run,)).fetchone():
                raise Interrupted
            db.execute("UPDATE survey_runs SET read_round=2 WHERE id=?", (run,))

    def queue_saved_gate_check(self, run):
        """Replay completed adaptive evidence through the normal leased worker."""
        with self.write() as db:
            row = self.run_row(db, run)
            if row["state"] != "completed" or row["read_round"] != 3:
                raise SurveyError("survey_active", "Finish all three rounds before rechecking the saved gate photos.", 409)
            db.execute("""UPDATE survey_runs SET state='queued',phase='read',read_round=2,adaptive_stage=2,
                          retries=0,retry_after=0,problem=NULL,updated=? WHERE id=?""", (time(), run))

    def queue_prediction_verification(self, run, request_id):
        with self.write() as db:
            row = self.run_row(db, run)
            if db.execute("SELECT 1 FROM survey_prediction_batches WHERE run=? AND id=?", (run, request_id)).fetchone():
                return request_id
            if row["state"] != "completed" or row["read_round"] != 3:
                raise SurveyError("survey_active", "Finish the previous survey round before checking estimated numbers.", 409)
            targets = []
            for home in self._prediction_houses(db, run):
                result = parsed(home["result"]) or {}
                prediction = result.get("prediction") or {}
                review = parsed(home["plate_review"]) or {}
                if (prediction.get("plate") and not result.get("plate")
                        and (review or not verified_prefix(result))
                        and review.get("action") not in ("correct", "corrected", "rejected")):
                    targets.append((home, prediction))
            if not targets:
                raise SurveyError("no_predictions", "This survey has no estimated numbers to check.", 409)
            now = time()
            db.execute("INSERT INTO survey_prediction_batches(run,id,created) VALUES(?,?,?)", (run, request_id, now))
            queue_confirmed_lessons(db, run)
            for home, prediction in targets:
                house = home["id"]
                prior = db.execute("""SELECT c.* FROM survey_prediction_checks c JOIN survey_prediction_batches b
                    ON b.run=c.run AND b.id=c.batch WHERE c.run=? AND c.house=? AND b.finished IS NOT NULL
                    ORDER BY b.created DESC LIMIT 1""", (run, house)).fetchone()
                state = {"batchId": request_id, "adaptiveRound": True}
                if prior:
                    state["priorStage"] = self._prior_prediction_stage(db, run, home, prior)
                db.execute("""INSERT INTO survey_prediction_checks(run,batch,house,expected,prediction,stage)
                              VALUES(?,?,?,?,?,?)""", (run, request_id, house, prediction["plate"], encode(prediction), encode(state)))
                if not prior or prior["status"] != "conflict" or prior["reason"] != "independent_view_unavailable":
                    continue
                archived = self._archived_prediction_proof(db, run, home, prior)
                if archived:
                    record, result, reading = archived
                    self._promote_prediction_proof(db, run, home, request_id, record, result, reading)
                    status = "matched" if compare_literal(record["literal"]) == compare_literal(prediction["plate"]) else "corrected"
                    db.execute("""UPDATE survey_prediction_checks SET status=?,reason=?,observed=?,evidence=?,updated=?
                        WHERE run=? AND batch=? AND house=?""", (status, status, record["literal"], encode([record]),
                                                              now, run, request_id, house))
                    settle_uses(db, run, house, status, status, batch=request_id)
            db.execute("""UPDATE survey_runs SET state='queued',phase='read',adaptive_stage=3,problem=NULL,
                          retries=0,retry_after=0,updated=? WHERE id=?""", (now, run))
            return request_id

    @staticmethod
    def _prior_prediction_stage(db, run, home, prior):
        stage = parsed(prior["stage"]) or {}
        version = parsed(home["target"]).get("outlineVersion", 1)
        shots = db.execute("""SELECT seq,digest,pose FROM survey_shots WHERE run=? AND house=? AND
            filename IS NOT NULL AND outline_version=? ORDER BY seq""", (run, home["id"], version)).fetchall()
        hashes = {s["seq"]: s["digest"] for s in shots}
        panos = {p["pano"] for s in shots if (p := parsed(s["pose"])) and p.get("pano")}
        # For a completed row the actual photos are authoritative, including earlier
        # phases which may have been superseded by a search from a second station.
        visited = [i for i in stage.get("visited", []) if i in hashes]
        reference = stage.get("reference") or {}
        return {"batchId": prior["batch"], "visited": visited, "visitedSources": {i: hashes[i] for i in visited},
                "capturedSources": [{"attempt": s["seq"], "sourceDigest": s["digest"], "pose": parsed(s["pose"])} for s in shots],
                "leads": [lead for lead in stage.get("leads", []) if lead.get("attempt") in hashes],
                "rejectedCandidates": [r for r in stage.get("rejectedCandidates", [])
                                       if r.get("sourceDigest") and r["sourceDigest"] == hashes.get(r.get("attempt"))],
                "reference": reference if reference.get("attempt") in hashes else None,
                "localReferences": {pano: ref for pano, ref in (stage.get("localReferences") or {}).items()
                                    if pano in panos and ref.get("sourceDigest") and
                                    ref["sourceDigest"] == hashes.get((ref.get("shot") or {}).get("seq"))},
                "checkedLocalReferences": [pano for pano in stage.get("checkedLocalReferences", []) if pano in panos],
                "bestAttempt": stage.get("bestAttempt") if stage.get("bestAttempt") in hashes else None}

    def _archived_prediction_proof(self, db, run, home, prior):
        """Validate a private, previously admitted proof against its original immutable files and household."""
        proofs = parsed(prior["evidence"])
        if not proofs:
            return None
        proof = proofs[0]
        required = ("attempt", "literal", "surface", "model", "sourceFile", "sourceDigest", "pose", "box", "filename", "digest")
        if not all(proof.get(k) for k in required):
            return None
        literal = plate_literal(proof.get("literal"))
        if not literal or self._neighbor_has_plate(db, run, home["id"], literal):
            return None
        identity = compare_literal(literal)
        history = db.execute("SELECT evidence FROM survey_prediction_checks WHERE run=? AND house=?", (run, home["id"]))
        if any(compare_literal(item.get("literal")) != identity for row in history for item in parsed(row["evidence"])):
            return None
        reviews = [parsed(r[0]) for r in db.execute("SELECT record FROM survey_reviews WHERE run=? AND house=?", (run, home["id"]))]
        if any(r["action"] == "rejected" and r.get("attempt") in (None, proof["attempt"]) for r in reviews):
            return None
        version = parsed(home["target"]).get("outlineVersion", 1)
        shot = db.execute("SELECT * FROM survey_shots WHERE run=? AND house=? AND seq=? AND outline_version=?",
                          (run, home["id"], proof["attempt"], version)).fetchone()
        if (not shot or not proof.get("box") or proof.get("surface") not in ("gate", "door") or
                not proof.get("model") or proof.get("ownershipVerified") is False or proof.get("readsAgreed") is False or
                compare_literal(proof.get("blindLiteral", literal)) != identity or
                shot["filename"] != proof["sourceFile"] or shot["digest"] != proof["sourceDigest"] or
                parsed(shot["pose"]) != proof["pose"] or
                proof["filename"] != f"{home['id']}-{shot['seq']}-{proof['digest'][:24]}.png" or
                self.photo(run, shot["filename"], digest=shot["digest"]) is None):
            return None
        crop = self.zoom_photo(run, proof["filename"])
        if not crop or sha256(crop).hexdigest() != proof["digest"]:
            return None
        # Legacy receipts could only be written after ownership and blind literal agreement
        # in _prediction_proof. Older versions did not serialize the separate blind transcript.
        record = {**proof, "sourceBatchId": prior["batch"], "outlineVersion": version,
                  "ownershipVerified": True, "readsAgreed": True, "verificationBasis": "owned_fixed_plate_blind_crop"}
        reading = parsed(shot["reading"]) or {}
        if reading.get("reason") == "confirmed" and compare_literal(reading.get("literal")) != identity:
            return None
        result = {"plate": literal, "reason": "confirmed", "attempt": shot["seq"], "surface": proof["surface"],
                  "box": proof["box"], "model": proof["model"], "ownershipVerified": True, "readsAgreed": True,
                  "sourceBatchId": prior["batch"], "captureSource": (parsed(shot["search"]) or {}).get("captureSource", "static")}
        for key in ("mount", "blindLiteral", "streetMarking"):
            if proof.get(key):
                result[key] = proof[key]
        reading = {**reading, "previous": {k: reading[k] for k in ("box", "reason", "surface") if k in reading},
                   "literal": literal, "reason": "confirmed", "belongs": True, "surface": proof["surface"], "box": proof["box"]}
        return record, result, reading

    def next_prediction_verifications(self, run, limit=3):
        with closing(self.connect()) as db:
            rows = db.execute("""SELECT c.* FROM survey_prediction_checks c
                JOIN survey_prediction_batches b ON b.run=c.run AND b.id=c.batch
                JOIN survey_houses h ON h.run=c.run AND h.id=c.house
                WHERE c.run=? AND b.finished IS NULL AND c.status='pending'
                ORDER BY c.updated,h.seq LIMIT ?""", (run, limit))
            return [{"batchId": r["batch"], "houseId": r["house"], "expected": r["expected"],
                     "stage": parsed(r["stage"]), "revision": r["revision"],
                     "excludePanos": [proof["pano"] for proof in parsed(r["evidence"])]} for r in rows]

    def reopen_prediction_evidence(self, run, batch_id, frames):
        """Resume former-reader failures for identified original plaque views in the same frozen batch."""
        return self._reopen_prediction_checks(run, batch_id, reader=2, frames=frames)

    def recover_prediction_reader(self, run, batch_id=None, *, owner=None):
        """Resume only unfixed former-reader cases the new ownership or station check can resolve."""
        return self._reopen_prediction_checks(run, batch_id, reader=3, owner=owner)

    def reopen_prediction_angles(self, run, batch_id, house_ids):
        """Continue selected exhausted views once, charging further captures to their original batch."""
        if not batch_id or house_ids is None:
            raise SurveyError("invalid_verification_batch", "Select an existing batch and a home to recheck.", 409)
        return self._reopen_prediction_checks(run, batch_id, reader=5, angle_houses=tuple(dict.fromkeys(house_ids)))

    def reopen_prediction_detail(self, run, batch_id, house_id, source_attempt, target_attempt):
        """Finish a prior unlinked station move with at most one registered optical detail."""
        if (not batch_id or not house_id or type(source_attempt) is not int or type(target_attempt) is not int
                or not 0 < source_attempt < target_attempt):
            raise SurveyError("invalid_replay_source", "Choose the original number photo and a new viewpoint photo from the same home.", 409)
        return self._reopen_prediction_checks(run, batch_id, reader=6, angle_houses=(house_id,),
                                              detail=(source_attempt, target_attempt))

    def _reopen_prediction_checks(self, run, batch_id, *, reader, frames=None, owner=None, angle_houses=None, detail=None):
        reopened = []
        with self.write(run, owner, running=bool(owner)) as db:
            run_row = self.run_row(db, run)
            batch = db.execute("SELECT * FROM survey_prediction_batches WHERE run=? ORDER BY created DESC LIMIT 1",
                               (run,)).fetchone()
            if not batch or (batch_id is not None and batch["id"] != batch_id):
                raise SurveyError("invalid_verification_batch", "Rechecking is available for original photos saved in this batch.", 409)
            batch_id = batch["id"]
            homes = {h["id"]: h for h in self._prediction_houses(db, run)}
            entries = {e["house"]: e for e in db.execute("SELECT * FROM survey_prediction_checks WHERE run=? AND batch=?",
                                                         (run, batch_id))}
            selected = angle_houses if angle_houses is not None else frames
            if selected is not None and not set(selected).issubset(entries):
                raise SurveyError("unknown_house", "This home is not in the number recheck batch.", 404)
            for house in entries if selected is None else selected:
                entry = entries[house]
                stage = parsed(entry["stage"])
                if (entry["status"] not in ("unverified", "conflict") or
                        (angle_houses is None and stage.get("readerVersion", 1) >= reader) or
                        db.execute("""SELECT 1 FROM survey_prediction_recoveries
                            WHERE run=? AND batch=? AND house=? AND reader=?""", (run, batch_id, house, reader)).fetchone()):
                    continue
                current = homes[house]
                review = parsed(current["plate_review"]) or {}
                if ((parsed(current["result"]) or {}).get("plate") or review.get("action") in ("correct", "corrected", "rejected")):
                    continue
                evidence = parsed(entry["evidence"])
                if angle_houses is not None:
                    if entry["status"] != "unverified" or not stage.get("adaptiveRound"):
                        continue
                    if detail:
                        sources = self._final_detail_job(db, run, current, stage, *detail)
                    else:
                        from house_survey_reverse import target_angle_leads
                        sources = target_angle_leads(self, run, current, stage)
                    if not sources:
                        continue
                    state = {**stage, "recoverTargetAngles": True, "recoveryAngleLeads": sources}
                    if detail:
                        state.update(finalDetailOnly=True, crossJobs=[])
                        state.pop("targetAnglesInvestigated", None)
                else:
                    submitted = None if frames is None else frames[house]
                    sources, state = self._reader_recovery(db, run, entry, stage, evidence, submitted, reader)
                    if not sources:
                        continue
                previous = {"status": entry["status"], "reason": entry["reason"], "observed": entry["observed"],
                            "stage": stage, "evidence": evidence}
                db.execute("INSERT INTO survey_prediction_recoveries VALUES(?,?,?,?,?,?,?)",
                           (run, batch_id, house, reader, encode(previous), encode(sources), time()))
                db.execute("""UPDATE survey_prediction_checks SET stage=?,status='pending',reason=NULL,updated=0,
                    revision=revision+1 WHERE run=? AND batch=? AND house=?""", (encode(state), run, batch_id, house))
                reopened.append(house)
            if reopened and batch["finished"] is not None:
                if run_row["state"] != "completed":
                    raise SurveyError("survey_active", "Wait for this batch to finish processing.", 409)
                db.execute("UPDATE survey_prediction_batches SET finished=NULL WHERE run=? AND id=?", (run, batch_id))
                db.execute("""UPDATE survey_runs SET state='queued',phase='read',adaptive_stage=3,problem=NULL,
                    retries=0,retry_after=0,updated=? WHERE id=?""", (time(), run))
        return reopened

    def _final_detail_job(self, db, run, home, stage, source, target):
        from house_survey_geometry import image_box
        from house_survey_reverse import FIXED, MAX_ADAPTIVE_VIEWS
        house, batch = home["id"], stage["batchId"]
        previous = db.execute("""SELECT frames FROM survey_prediction_recoveries
            WHERE run=? AND batch=? AND house=? AND reader=5""", (run, batch, house)).fetchone()
        if not previous or not stage.get("reference"):
            return []
        moves = parsed(previous["frames"])
        shots = db.execute("SELECT * FROM survey_shots WHERE run=? AND house=?", (run, house)).fetchall()
        by_seq = {s["seq"]: s for s in shots}
        anchor, wide = by_seq.get(source), by_seq.get(target)
        outline = parsed(home["target"]).get("outlineVersion", 1)
        if not all(s and s["filename"] and s["digest"] and s["outline_version"] == outline for s in (anchor, wide)):
            return []
        pose, original = parsed(wide["pose"]), parsed(anchor["pose"])
        search = parsed(wide["search"]) or {}
        if (not pose or not original or pose["pano"] == original["pano"] or distance_metres(pose["point"], original["point"]) < 2
                or search.get("action") != "move" or search.get("reverseBatch") != batch or search.get("archiveFile")):
            return []
        if not any(m["kind"] == "new_station" and not m.get("sourceAttempt") and m["pano"] == pose["pano"] for m in moves):
            return []
        marker = stage.get("registeredMarker") or {}
        box = image_box(marker.get("anchorBox"))
        if not (box and marker.get("anchorAttempt") == source and marker.get("anchorDigest") == anchor["digest"]
                and any(m["kind"] == "cross_view" and m.get("sourceDigest") == anchor["digest"] and
                        m.get("sourceBox") == box and m.get("sourceAttempt") == source for m in moves)):
            return []
        if any(c.get("registered") and c.get("sourceDigest") == wide["digest"] for c in stage.get("checkedCrops", [])):
            return []
        options = {tuple(b) for c in stage.get("rejectedCandidates", []) if c.get("attempt") == target
                   and c.get("sourceDigest") == wide["digest"] and c.get("mount") in FIXED
                   and c.get("reason") in ("outside_frontage", "crop_unreadable") and (b := image_box(c.get("box")))}
        same_batch = [parsed(s["search"]) or {} for s in shots if parsed(s["pose"])]
        used = sum(s.get("reverseBatch") == batch and not s.get("archiveFile") for s in same_batch)
        if len(options) != 1 or used >= MAX_ADAPTIVE_VIEWS or any(s.get("finalDetailTarget") == wide["digest"] for s in same_batch):
            return []
        if any(self.photo(run, s["filename"], digest=s["digest"]) is None for s in (anchor, wide)):
            return []
        return [{"kind": "final_detail", "sourceAttempt": source, "sourceDigest": anchor["digest"], "sourceBox": box,
                 "attempt": target, "targetDigest": wide["digest"], "targetBox": list(options.pop())}]

    def _reader_recovery(self, db, run, entry, stage, evidence, submitted, reader):
        explicit = submitted is not None
        alternate = False
        if explicit:
            eligible = {lead["attempt"] for lead in stage.get("leads", []) if lead.get("possiblePlaque")}
            eligible.intersection_update(stage.get("visited", []))
            if not all(int(attempt) in eligible for attempt in submitted):
                raise SurveyError("invalid_replay_source", "Rechecking requires the same original photo with the possible number already marked.", 409)
        elif entry["status"] == "unverified":
            from house_survey_reverse import recoverable_unknown_surface
            submitted = {candidate["attempt"]: candidate["sourceDigest"] for candidate in stage.get("rejectedCandidates", [])
                         if recoverable_unknown_surface(candidate) and candidate["attempt"] in stage.get("visited", [])}
        elif entry["reason"] == "independent_view_unavailable" and evidence:
            first = evidence[0]
            if not all(compare_literal(p["literal"]) == compare_literal(first["literal"]) and
                       (p["pano"] == first["pano"] or distance_metres(p["point"], first["point"]) < 2) for p in evidence):
                return None, None
            alternate = True
            submitted = {first["attempt"]: first["sourceDigest"]}
        else:
            return None, None
        sources = {}
        for attempt, digest in submitted.items():
            attempt = int(attempt)
            shot = db.execute("SELECT filename,digest FROM survey_shots WHERE run=? AND house=? AND seq=?",
                              (run, entry["house"], attempt)).fetchone()
            if not shot or not shot["filename"] or shot["digest"] != digest or self.photo(run, shot["filename"], digest=digest) is None:
                if explicit:
                    raise SurveyError("invalid_replay_source", "Rechecking requires the same original photo with the possible number already marked.", 409)
                continue
            sources[attempt] = digest
        state = {**stage, "readerReplayAttempts": [] if alternate else sorted(sources)}
        if reader == 3:
            state.pop("fixedReplayVersion", None)
            if alternate:
                state["independentStationReplay"] = True
        return sources, state

    def _prediction_proof(self, db, run, house, proof):
        result, reading = proof["result"], proof["reading"]
        shot = db.execute("SELECT * FROM survey_shots WHERE run=? AND house=? AND seq=?",
                          (run, house, proof["attempt"])).fetchone()
        literal = result.get("plate")
        target = db.execute("SELECT target FROM survey_houses WHERE run=? AND id=?", (run, house)).fetchone()
        if (not shot or not target or shot["outline_version"] != parsed(target["target"]).get("outlineVersion", 1) or
                not shot["filename"] or shot["digest"] != proof["sourceDigest"] or
                result.get("attempt") != shot["seq"] or not proof["crop"] or not plate_literal(literal) or
                result.get("surface") not in ("gate", "door") or not result.get("box") or
                compare_literal(result.get("blindLiteral", literal)) != compare_literal(literal) or
                not result.get("readsAgreed") or not result.get("ownershipVerified") or
                compare_literal(reading.get("literal")) != compare_literal(literal)):
            raise ValueError("Prediction verification requires a source frame and an independently read physical plate")
        pose = parsed(shot["pose"])
        if not pose or not pose.get("pano") or not pose.get("point"):
            raise ValueError("Missing Street View station for prediction verification")
        digest = sha256(proof["crop"]).hexdigest()
        filename = f"{house}-{shot['seq']}-{digest[:24]}.png"
        atomic_bytes(self.evidence / run / "zoom" / filename, proof["crop"])
        return {"attempt": shot["seq"], "literal": literal, "sourceDigest": shot["digest"],
                "filename": filename, "digest": digest, "pano": pose["pano"], "point": pose["point"],
                "pose": pose, "box": result["box"], "surface": result["surface"], "model": result["model"],
                "readsAgreed": True, "ownershipVerified": True, "outlineVersion": shot["outline_version"],
                "verificationBasis": "owned_fixed_plate_blind_crop",
                **{k: result[k] for k in ("mount", "blindLiteral", "streetMarking") if result.get(k)},
                "sourceFile": shot["filename"], "photoUrl": f"{EVIDENCE_URL}{run}/photos/{shot['filename']}",
                "zoomUrl": f"{EVIDENCE_URL}{run}/zoom/{filename}"}

    def _promote_prediction_proof(self, db, run, home, batch, record, result, reading):
        result = {**result, "verificationBasis": "owned_fixed_plate_blind_crop",
                  "predictionVerificationBatch": batch, "predictionVerifiedAt": time()}
        reading = {**reading, "zoom": {"filename": record["filename"], "digest": record["digest"],
                   "sourceDigest": record["sourceDigest"], "model": result["model"], "literal": result["plate"],
                   "reason": "confirmed", "captureSource": result.get("captureSource"),
                   "streetMarking": result.get("streetMarking")}}
        self._write_reading(db, run, home["id"], result, parsed(home["entrance"]), reading=reading)

    def neighbor_has_plate(self, run, house, literal):
        with closing(self.connect()) as db:
            return self._neighbor_has_plate(db, run, house, literal)

    def _neighbor_has_plate(self, db, run, house, literal):
        homes = self._prediction_houses(db, run)
        current = next(h for h in homes if h["id"] == house)
        target = parsed(current["target"])
        historical = {}
        for check in db.execute("""SELECT house,evidence FROM survey_prediction_checks WHERE run=?
                                  AND status='conflict' AND reason='independent_view_unavailable'""", (run,)):
            historical.setdefault(check["house"], set()).update(compare_literal(p.get("literal")) for p in parsed(check["evidence"]))
        number = compare_literal(literal)
        for home in homes:
            if home["id"] == house:
                continue
            review = parsed(home["plate_review"])
            result = parsed(home["result"]) or {}
            known = result.get("plate") if not review else (
                review.get("literal") if review["action"] in ("correct", "corrected") else None)
            observed = {compare_literal(known)} if known or review else historical.get(home["id"], set())
            if number not in observed:
                continue
            other = parsed(home["target"])
            if target.get("street") and other.get("street") and target["street"].casefold() != other["street"].casefold():
                continue
            if distance_metres(target["anchor"], other["anchor"]) <= 25:
                return True
        return False

    def advance_prediction_verification(self, run, owner, item, new_state, proof, exhausted):
        house, batch = item["houseId"], item["batchId"]
        with self.write(run, owner, running=True) as db:
            row = db.execute("SELECT * FROM survey_prediction_checks WHERE run=? AND batch=? AND house=?",
                             (run, batch, house)).fetchone()
            if not row or row["status"] != "pending" or row["revision"] != item["revision"]:
                raise Interrupted
            evidence = parsed(row["evidence"])
            status, reason, observed = "pending", None, row["observed"]
            stage = {**new_state, "batchId": batch}
            if proof:
                record = self._prediction_proof(db, run, house, proof)
                literal = record["literal"]
                evidence.append(record)
                historical = db.execute("SELECT evidence FROM survey_prediction_checks WHERE run=? AND house=?",
                                        (run, house))
                if self._neighbor_has_plate(db, run, house, literal):
                    status, reason, observed = "conflict", "duplicate_number", literal
                elif any(compare_literal(prior["literal"]) != compare_literal(literal)
                         for check in historical for prior in parsed(check["evidence"])):
                    status, reason, observed = "conflict", "conflicting_reads", None
                else:
                    matched = compare_literal(literal) == compare_literal(row["expected"])
                    status = reason = "matched" if matched else "corrected"
                    observed = literal
                if status in ("matched", "corrected"):
                    home = db.execute("SELECT id,entrance FROM survey_houses WHERE run=? AND id=?", (run, house)).fetchone()
                    self._promote_prediction_proof(db, run, home, batch, record, proof["result"], proof["reading"])
            elif exhausted:
                if evidence:
                    status, reason = "conflict", "independent_view_unavailable"
                else:
                    status, reason = "unverified", stage.get("reason") or "no_verified_plate"
            if status in ("unverified", "conflict") and not stage.get("bestAttempt"):
                first_photo = db.execute("""SELECT seq FROM survey_shots WHERE run=? AND house=?
                    AND filename IS NOT NULL ORDER BY seq LIMIT 1""", (run, house)).fetchone()
                stage["bestAttempt"] = evidence[0]["attempt"] if evidence else (first_photo[0] if first_photo else None)
            db.execute("""UPDATE survey_prediction_checks SET status=?,reason=?,observed=?,stage=?,evidence=?,
                          revision=revision+1,updated=? WHERE run=? AND batch=? AND house=?""",
                       (status, reason, observed, encode(stage), encode(evidence), time(), run, batch, house))
            if status != "pending":
                settle_uses(db, run, house, status, reason, batch=batch)
            return status

    def finish_prediction_verification(self, run, owner, predictions):
        with self.write(run, owner, running=True) as db:
            batch = db.execute("SELECT id FROM survey_prediction_batches WHERE run=? AND finished IS NULL", (run,)).fetchone()
            if not batch or db.execute("SELECT 1 FROM survey_prediction_checks WHERE run=? AND batch=? AND status='pending'",
                                       (run, batch["id"])).fetchone():
                raise Interrupted
            now = time()
            self.write_predictions(db, run, predictions)
            db.execute("UPDATE survey_prediction_batches SET finished=? WHERE run=? AND id=?", (now, run, batch["id"]))
            db.execute("UPDATE survey_runs SET phase='report',adaptive_stage=2,updated=? WHERE id=?", (now, run))

    def save_gate_pair(self, run, owner, homes, fingerprint, updates, *, first_round):
        ids = [home["id"] for home in homes]
        if len(ids) != 2 or set(ids) != set(updates):
            raise ValueError("A gate comparison must account for both households")
        with self.write(run, owner, running=True) as db:
            for home, neighbor in (homes, homes[::-1]):
                house, other = home["id"], neighbor["id"]
                row = db.execute("SELECT * FROM survey_houses WHERE run=? AND id=?", (run, house)).fetchone()
                gate = parsed(row["gate_result"]) or {"reason": "incomplete_views"}
                result = parsed(row["result"]) or {}
                update = updates[house]
                resolution = update["resolution"]
                checks = gate.setdefault("pairChecks", {})
                checks[other] = {"input": fingerprint, "status": resolution["status"]}
                if resolution["status"] == "distinct" or (gate.get("gateResolution") or {}).get("status") != "distinct":
                    gate["gateResolution"] = resolution
                if resolution["status"] == "distinct" and result.get("sharedGateWith") == neighbor["seq"]:
                    result.pop("sharedGateWith")
                    if result.get("reason") == "ambiguous":
                        result["reason"] = "no_verified_plate"
                    db.execute("UPDATE survey_houses SET result=? WHERE run=? AND id=?", (encode(result), run, house))
                entrance = update.get("entrance") or parsed(row["entrance"])
                if update.get("entrance"):
                    db.execute("UPDATE survey_houses SET entrance=? WHERE run=? AND id=?", (encode(entrance), run, house))
                verified = update.get("result")
                if verified and not result.get("plate") and self._gate_pair_number_agrees(db, run, house, result, verified):
                    self._write_reading(db, run, house, verified, entrance, reading=update["reading"], crop=update["crop"])
                    if first_round:
                        gate.update(verified)
                db.execute("UPDATE survey_houses SET gate_result=? WHERE run=? AND id=?", (encode(gate), run, house))

    def _gate_pair_number_agrees(self, db, run, house, result, verified):
        literal = compare_literal(plate_literal(verified.get("plate")))
        prefix = verified_prefix(result)
        if not literal or (prefix and not literal.startswith(prefix)):
            return False
        recent = db.execute("""SELECT record FROM survey_reviews WHERE run=? AND house=?
                            AND json_extract(record,'$.action')<>'located' ORDER BY id DESC LIMIT 1""",
                           (run, house)).fetchone()
        review = parsed(recent["record"]) if recent else {}
        if review.get("action") == "rejected":
            return False
        if review.get("action") in ("correct", "corrected") and compare_literal(review.get("literal")) != literal:
            return False
        return not self._neighbor_has_plate(db, run, house, literal)

    def finish_predictions(self, run, owner, predictions):
        with self.write(run, owner, running=True) as db:
            if db.execute("SELECT 1 FROM survey_houses WHERE run=? AND read_done=0", (run,)).fetchone():
                raise Interrupted
            self.write_predictions(db, run, predictions)
            db.execute("UPDATE survey_runs SET read_round=3,phase='report',updated=? WHERE id=?", (time(), run))

    @staticmethod
    def write_predictions(db, run, predictions):
        for home in db.execute("SELECT id,result FROM survey_houses WHERE run=?", (run,)).fetchall():
            result = parsed(home["result"]) or {}
            prior = result.pop("prediction", None)
            if prediction := predictions.get(home["id"]):
                result["prediction"] = prediction
            if prior != prediction:
                db.execute("UPDATE survey_houses SET result=? WHERE run=? AND id=?", (encode(result), run, home["id"]))

    def update_completed_predictions(self, run, predictions):
        with self.write() as db:
            row = self.run_row(db, run)
            if row["state"] != "completed" or row["read_round"] != 3:
                raise SurveyError("survey_active", "Wait for the batch to finish before updating estimates.", 409)
            self.write_predictions(db, run, predictions)

    def prediction_houses(self, run):
        with closing(self.connect()) as db:
            return self._prediction_houses(db, run)

    @staticmethod
    def _prediction_houses(db, run):
        return db.execute("""SELECT h.*,
                (SELECT CASE WHEN json_extract(r.record,'$.action')='unreadable'
                                 AND r.created<COALESCE(json_extract(h.result,'$.predictionVerifiedAt'),0)
                             THEN NULL ELSE r.record END
                 FROM survey_reviews r WHERE r.run=h.run AND r.house=h.id
                  AND json_extract(r.record,'$.action')<>'located' ORDER BY r.id DESC LIMIT 1) AS plate_review
                FROM survey_houses h WHERE h.run=? ORDER BY h.seq""", (run,)).fetchall()

    def inspection(self, run, house):
        with closing(self.connect()) as db:
            row = db.execute("SELECT state FROM survey_inspections WHERE run=? AND house=?", (run, house)).fetchone()
            return parsed(row[0]) if row else None

    def save_inspection(self, run, owner, house, state):
        with self.write(run, owner, running=True) as db:
            db.execute("""INSERT INTO survey_inspections VALUES(?,?,?)
                          ON CONFLICT(run,house) DO UPDATE SET state=excluded.state""", (run, house, encode(state)))

    def camera_steps(self, run, house, attempt, scope):
        with closing(self.connect()) as db:
            return [{"id": row["id"], "request": parsed(row["requested"]), "result": parsed(row["result"])}
                    for row in db.execute("""SELECT * FROM survey_camera_steps
                        WHERE run=? AND house=? AND attempt=? AND scope=? ORDER BY id""", (run, house, attempt, scope))]

    def camera_repairs(self, run, house, epoch):
        with closing(self.connect()) as db:
            return db.execute("""SELECT count(*) FROM survey_camera_steps
                WHERE run=? AND house=? AND epoch=? AND repair=1""", (run, house, epoch)).fetchone()[0]

    def save_camera_step(self, run, owner, house, attempt, scope, epoch, model, request, result, *, repair=False):
        with self.write(run, owner, running=True) as db:
            row = db.execute("""INSERT INTO survey_camera_steps
                (run,house,attempt,scope,epoch,repair,model,requested,result)
                VALUES (?,?,?,?,?,?,?,?,?)""", (run, house, attempt, scope, epoch, repair, model, encode(request), encode(result)))
            return {"id": row.lastrowid, "request": request, "result": result}

    def record_camera_event(self, run, owner, house, call_id, kind, detail):
        with self.write(run, owner, running=True) as db:
            record = db.execute("""INSERT INTO survey_camera_events(run,house,call_id,kind,detail) VALUES(?,?,?,?,?)
                ON CONFLICT(run,house,call_id,kind) DO NOTHING""", (run, house, call_id, kind, encode(detail)))
            if not record.rowcount:
                return
            if kind == "tool_called":
                self._set_camera_activity(db, run, owner, house, detail["action"], tool_call=call_id)
            elif kind == "tool_output":
                db.execute("DELETE FROM survey_camera_activity WHERE run=? AND lease=? AND tool_call=?",
                           (run, owner, call_id))

    def record_house_usage(self, run, owner, house, kind, model, usage):
        with self.write(run, owner, running=True) as db:
            db.execute("""INSERT INTO survey_house_usage VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(run,house,kind,model) DO UPDATE SET requests=requests+excluded.requests,
                input_tokens=input_tokens+excluded.input_tokens, cached_tokens=cached_tokens+excluded.cached_tokens,
                output_tokens=output_tokens+excluded.output_tokens""",
                (run, house, kind, model, usage["requests"], usage["inputTokens"],
                 usage["cachedInputTokens"], usage["outputTokens"]))

    @staticmethod
    def _camera_snapshots(db, run, shots):
        steps, usage = {}, {}
        for row in db.execute("""SELECT house, sum(requests), sum(input_tokens), sum(cached_tokens), sum(output_tokens)
                                FROM survey_house_usage WHERE run=? GROUP BY house""", (run,)):
            usage[row[0]] = dict(zip(("requests", "inputTokens", "cachedInputTokens", "outputTokens"), row[1:]))
        by_attempt = {key: {shot["attempt"]: shot for shot in images} for key, images in shots.items()}
        captures = {shot["search"]["cameraStep"]: shot for images in shots.values() for shot in images
                    if shot.get("search") and shot["search"].get("cameraStep")}
        for row in db.execute("SELECT * FROM survey_camera_steps WHERE run=? ORDER BY id", (run,)):
            result = parsed(row["result"])
            pose = result.pop("pose", None)
            result.pop("focus", None)
            if pose:
                result["fov"] = pose["fov"]
            house = row["house"]
            source = by_attempt.get(house, {}).get(row["attempt"], {})
            linked = captures.get(row["id"]) or by_attempt.get(house, {}).get(result.get("existingAttempt"))
            if linked:
                result["photo"] = {"attempt": linked["attempt"], "state": linked["state"], "sha256": linked["sha256"],
                                   "url": linked["photoUrl"], "fov": (linked["pose"] or {}).get("fov"),
                                   "source": (linked["search"] or {}).get("captureSource", "static")}
            steps.setdefault(house, []).append({"id": row["id"], "fromAttempt": row["attempt"],
                "sourceSha256": source.get("sha256"), "model": row["model"], "repair": bool(row["repair"]),
                "requested": parsed(row["requested"]), "result": result})
        return steps, usage

    def camera_lessons(self, run):
        with closing(self.connect()) as db:
            return [dict(row) for row in db.execute("""SELECT surface,cue,method,MAX(l.id) AS id
                          FROM survey_camera_lessons l JOIN survey_houses h ON h.run=l.run AND h.id=l.house
                          WHERE json_extract(h.result,'$.ownershipVerified')=1 AND NOT EXISTS
                          (SELECT 1 FROM survey_reviews r WHERE r.run=l.run AND r.house=l.house
                            AND r.id=(SELECT MAX(x.id) FROM survey_reviews x WHERE x.run=l.run AND x.house=l.house
                                      AND json_extract(x.record,'$.action')<>'located')
                            AND json_extract(r.record,'$.action') IN ('rejected','corrected','unreadable'))
                          GROUP BY surface,cue,method ORDER BY MAX(l.run=?) DESC,MAX(l.id) DESC LIMIT 8""", (run,))]

    def revisit_with_lessons(self, run, owner):
        with self.write(run, owner, running=True) as db:
            db.execute("UPDATE survey_runs SET adaptive_stage=2 WHERE id=?", (run,))
            houses = db.execute("""SELECT h.id,i.state FROM survey_houses h JOIN survey_inspections i
                         ON i.run=h.run AND i.house=h.id WHERE h.run=? AND json_extract(h.result,'$.plate') IS NULL
                         AND json_extract(h.result,'$.reason') IN ('unreadable','incomplete_views','occluded','ambiguous')
                         AND EXISTS (SELECT 1 FROM survey_camera_lessons l WHERE l.run=h.run AND l.method='native'
                                     AND l.id>COALESCE(json_extract(i.state,'$.latestLesson'),0))
                         AND NOT EXISTS (SELECT 1 FROM survey_shots s WHERE s.run=h.run AND s.house=h.id
                                         AND json_extract(s.search,'$.captureSource')='native' AND s.filename IS NOT NULL)""",
                        (run,)).fetchall()
            for house in houses:
                state = {**parsed(house["state"]), "revisit": True}
                db.execute("UPDATE survey_inspections SET state=? WHERE run=? AND house=?", (encode(state), run, house["id"]))
                db.execute("UPDATE survey_houses SET read_done=0 WHERE run=? AND id=?", (run, house["id"]))
            return bool(houses)

    def queue_house_recheck(self, run, house, number):
        with self.write() as db:
            row = self.run_row(db, run)
            if row["state"] != "completed":
                raise SurveyError("survey_active", "This survey is running. You can recheck individual homes once it finishes.", 409)
            home = db.execute("SELECT result FROM survey_houses WHERE run=? AND id=?", (run, house)).fetchone()
            if not home:
                raise SurveyError("unknown_house", "Evidence for this home was not found.", 404)
            if (parsed(home["result"]) or {}).get("plate"):
                raise SurveyError("already_confirmed", "This home already has a verified number. Use manual review to correct it.", 409)
            state = {"stage": "door", "round": 2, "revisit": True, "recheckEpoch": uuid4().hex, "numberHint": number}
            db.execute("""INSERT INTO survey_inspections VALUES(?,?,?)
                          ON CONFLICT(run,house) DO UPDATE SET state=excluded.state""", (run, house, encode(state)))
            db.execute("UPDATE survey_houses SET read_done=0 WHERE run=? AND id=?", (run, house))
            db.execute("""UPDATE survey_runs SET adaptive_stage=2,read_round=2,state='queued',phase='read',problem=NULL,
                          retries=0,retry_after=0,updated=? WHERE id=?""", (time(), run))

    def restore_frontage_inputs(self, run, owner, key):
        with closing(self.connect()) as db:
            original = db.execute("""SELECT c.run,c.result FROM survey_roof_inputs i
                JOIN survey_census_segments c ON c.run=i.source_run WHERE i.run=? AND c.id=?""", (run, key)).fetchone()
        if not original or not original["result"]:
            return False
        result = parsed(original["result"])
        if "inventory" not in result or "viewIndex" not in result:
            return False
        views = []
        for item in result["viewIndex"]:
            raw = self.frontage_photo(original["run"], item["sha256"])
            if raw is None:
                return False
            views.append({**item, "raw": raw})
        self.census_result(run, owner, key, result, views)
        return True

    def roof_checks(self, run):
        with closing(self.connect()) as db:
            return {r["id"]: (parsed(r["inventory"]), parsed(r["views"])) for r in db.execute(
                "SELECT * FROM survey_roof_checks WHERE run=?", (run,))}

    def save_roof_check(self, run, owner, key, inventory, views):
        with self.write(run, owner, running=True) as db:
            index = self.archive_frontages(run, [], views, all_views=True)
            db.execute("INSERT OR IGNORE INTO survey_roof_checks VALUES (?,?,?,?)",
                       (run, key, encode(inventory), encode(index)))

    def save_roof_plan(self, run, owner, plan):
        houses, gaps, _ = plan
        with self.write(run, owner, running=True) as db:
            versions = dict(db.execute("SELECT house,max(version) FROM survey_outlines WHERE run=? GROUP BY house", (run,)))
            if versions:
                for item in [*houses, *gaps]:
                    if item["id"] in versions:
                        item["outlineVersion"] = versions[item["id"]]+1
                # These unshot preview targets are replaced in one transaction. Their original
                # versioned outlines and all source observations remain accessible as evidence.
                db.execute("DELETE FROM survey_houses WHERE run=?", (run,))
                db.execute("UPDATE survey_runs SET outline_epoch=outline_epoch+1 WHERE id=?", (run,))
            self.save_plan(db, run, plan)
            summary = {"version": ROOF_PLAN_VERSION, "paired": sum(h.get("boundaryStatus") == "roof_matched" for h in houses),
                       "gateOnly": sum(h.get("boundaryStatus") == "gate_only" for h in houses),
                       "roofOnly": sum(g["issue"] == "roof_candidate" for g in gaps)}
            db.execute("INSERT INTO survey_roof_plans VALUES (?,?) ON CONFLICT(run) DO UPDATE SET summary=excluded.summary", (run, encode(summary)))

    def plan(self, run, owner, plan):
        with self.write(run, owner, running=True) as db:
            self.save_plan(db, run, plan)

    def edit_result(self, nonce, run, revision):
        with closing(self.connect()) as db:
            prior = db.execute("SELECT run,spec FROM survey_edits WHERE nonce=?", (nonce,)).fetchone()
            if prior and (prior["run"] != run or parsed(prior["spec"]) != revision):
                raise SurveyError("request_conflict", "This request ID was used for another outline correction.", 409)
            if prior:
                return run
            child = db.execute("SELECT id,parent,spec FROM survey_runs WHERE nonce=?", (nonce,)).fetchone()
            if child and (child["parent"] != run or parsed(child["spec"]).get("revision") != revision):
                raise SurveyError("request_conflict", "This request ID was used for another survey.", 409)
            return child["id"] if child else None

    def obstacles(self, run):
        with closing(self.connect()) as db:
            return parsed(self.run_row(db, run)["obstacles"])

    def outlines(self, run, house, version=None):
        with closing(self.connect()) as db:
            rows = db.execute("""SELECT version,target FROM survey_outlines WHERE run=? AND house=?
                                 AND (? IS NULL OR version=?) ORDER BY version""", (run, house, version, version))
            return [{"version": row["version"], "target": parsed(row["target"])} for row in rows]

    def require_google(self, run):
        with closing(self.connect()) as db:
            if self.run_row(db, run)["source"] != "google":
                raise SurveyError("unknown_survey", "Could not find this Google survey.", 404)

    def attempt_limit(self):
        with closing(self.connect()) as db:
            return db.execute("SELECT attempt_limit FROM survey_policy WHERE id=1").fetchone()[0]

    def edit_pending(self, run, nonce, revision, epoch, revisions, obstacles, geo):
        """Change only unphotographed targets. Keep the numbered, already-started prefix fixed."""
        ids = set(revision["houseIds"])
        with self.write() as db:
            row = self.run_row(db, run)
            prior = db.execute("SELECT run,spec FROM survey_edits WHERE nonce=?", (nonce,)).fetchone()
            if prior:
                if prior["run"] != run or parsed(prior["spec"]) != revision:
                    raise SurveyError("request_conflict", "This request ID was used for another outline correction.", 409)
                return True
            if row["outline_epoch"] != epoch:
                raise SurveyError("outline_changed", "The outline has changed. Select it again.", 409)
            if row["phase"] != "capture":
                return False
            started = {r[0] for r in db.execute("SELECT DISTINCT house FROM survey_shots WHERE run=?", (run,))}
            if ids & started:
                return False
            targets = (parsed(r[0]) for r in db.execute("SELECT target FROM survey_houses WHERE run=? ORDER BY seq", (run,)))
            pending = [target for target in targets if target["id"] not in started | ids]
            ordered = geo.order([*pending, *revisions], parsed(row["start"]))
            # An exterior director can be inspecting previews while the operator
            # edits the outline. Those discarded camera decisions have no photograph.
            db.execute("""DELETE FROM survey_camera_lesson_uses WHERE run=? AND NOT EXISTS
                          (SELECT 1 FROM survey_shots s WHERE s.run=survey_camera_lesson_uses.run
                           AND s.house=survey_camera_lesson_uses.house)""", (run,))
            db.execute("""DELETE FROM survey_houses WHERE run=? AND NOT EXISTS
                          (SELECT 1 FROM survey_shots p WHERE p.run=survey_houses.run AND p.house=survey_houses.id)""", (run,))
            db.executemany("INSERT INTO survey_houses(run,id,seq,target) VALUES(?,?,?,?)",
                           ((run, h["id"], n, encode(h)) for n, h in enumerate(ordered, len(started) + 1)))
            self.save_outlines(db, run, revisions)
            gaps = [g for g in parsed(row["gaps"]) if g["id"] not in ids]
            db.execute("UPDATE survey_runs SET gaps=?,obstacles=?,outline_epoch=outline_epoch+1,updated=? WHERE id=?",
                       (encode(gaps), encode(obstacles), time(), run))
            db.execute("INSERT INTO survey_edits VALUES(?,?,?)", (nonce, run, encode(revision)))
            return True

    def phase(self, run, owner, phase):
        prior, incomplete = {"read": ("capture", "capture_done"), "report": ("read", "read_done")}[phase]
        with self.write(run, owner, running=True) as db:
            row = self.run_row(db, run)
            column = "capture_done" if incomplete == "capture_done" else "read_done"
            if row["phase"] != prior or db.execute(f"SELECT 1 FROM survey_houses WHERE run=? AND {column}=0", (run,)).fetchone():
                raise Interrupted
            db.execute("UPDATE survey_runs SET phase=?, updated=? WHERE id=?", (phase, time(), run))

    def frontage_checks(self, run):
        with closing(self.connect()) as db:
            return {r["row_key"]: parsed(r["targets"]) for r in db.execute(
                "SELECT row_key,targets FROM survey_frontage_checks WHERE run=?", (run,))}

    def save_frontage_check(self, run, owner, key, targets, views):
        with self.write(run, owner, running=True) as db:
            self.record_frontage_check(db, run, key, targets, views)

    def record_frontage_check(self, db, run, key, targets, views):
        self.archive_frontages(run, targets, views)
        db.execute("INSERT INTO survey_frontage_checks VALUES (?,?,?)", (run, key, encode(targets)))

    def archive_frontages(self, run, targets, views, *, all_views=False):
        photos, index = {}, []
        for view in views:
            digest = sha256(view["raw"]).hexdigest()
            photos[digest] = view["raw"]
            if all_views:
                index.append({**{k: v for k, v in view.items() if k != "raw"}, "sha256": digest})
        referenced = {v["sha256"] for h in targets for v in h["gateBoundary"]["views"]}
        for digest in referenced | (photos.keys() if all_views else set()):
            if self.frontage_photo(run, digest) is None:
                if digest not in photos:
                    raise SurveyError("missing_evidence", "The original outline image is missing or damaged. Capture it again.")
                atomic_bytes(self.evidence / run / "frontage" / digest, photos[digest])
        for home in targets:
            home["gateBoundary"]["run"] = run
        return index

    def census_queue(self, run, owner, rows):
        with self.write(run, owner, running=True) as db:
            db.executemany("INSERT OR IGNORE INTO survey_census_segments(run,id,core) VALUES (?,?,?)",
                           ((run, row.key(), encode(mapping(row.geo.geographic(row.core())))) for row in rows))
            return {r["id"]: parsed(r["result"]) for r in db.execute(
                "SELECT id,result FROM survey_census_segments WHERE run=?", (run,))}

    def census_initial(self, run, owner, key):
        with self.write(run, owner, running=True) as db:
            row = db.execute("SELECT inventory FROM survey_census_initial WHERE run=? AND id=?", (run, key)).fetchone()
            return parsed(row[0]) if row else None

    def saved_census(self, run):
        with closing(self.connect()) as db:
            if db.execute("SELECT 1 FROM survey_edits WHERE run=? LIMIT 1", (run,)).fetchone():
                return {}
            return {row["id"]: parsed(row["result"]) for row in db.execute(
                "SELECT id,result FROM survey_census_segments WHERE run=? AND result IS NOT NULL", (run,))}

    def census_initial_views(self, run, owner, key):
        with self.write(run, owner, running=True) as db:
            row = db.execute("SELECT views FROM survey_census_initial WHERE run=? AND id=?", (run, key)).fetchone()
        if row is None:
            return None
        views = []
        for view in parsed(row[0]):
            digest = view.pop("sha256")
            raw = self.frontage_photo(run, digest)
            if raw is None:
                return None
            views.append({**view, "raw": raw})
        return views

    def save_census_initial(self, run, owner, key, reading, views):
        with self.write(run, owner, running=True) as db:
            if not db.execute("SELECT 1 FROM survey_census_segments WHERE run=? AND id=? AND result IS NULL",
                              (run, key)).fetchone():
                raise Interrupted
            index = self.archive_frontages(run, [], views, all_views=True)
            db.execute("""INSERT INTO survey_census_initial(run,id,inventory,views) VALUES (?,?,?,?)
                          ON CONFLICT(run,id) DO UPDATE SET inventory=excluded.inventory,views=excluded.views""",
                       (run, key, encode(reading), encode(index)))

    def record_census_usage(self, run, kind, model, usage):
        # An authorized request may return its token receipt after its lease ends.
        # Recording it only updates the accounting for the run that issued the request.
        with self.write() as db:
            db.execute("""INSERT INTO survey_census_usage VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(run,kind,model) DO UPDATE SET requests=requests+excluded.requests,
                input_tokens=input_tokens+excluded.input_tokens, cached_tokens=cached_tokens+excluded.cached_tokens,
                output_tokens=output_tokens+excluded.output_tokens""",
                (run, kind, model, usage["requests"], usage["inputTokens"],
                 usage["cachedInputTokens"], usage["outputTokens"]))

    def census_result(self, run, owner, key, result, views):
        with self.write(run, owner, running=True) as db:
            pending = db.execute("SELECT result IS NULL FROM survey_census_segments WHERE run=? AND id=?",
                                 (run, key)).fetchone()
            if not pending:
                raise Interrupted
            if not pending[0]:
                return
            index = self.archive_frontages(run, [*result["houses"], *result.get("overlapHouses", [])],
                                           views, all_views="inventory" in result)
            if "inventory" in result:
                result = {**result, "viewIndex": index}
            db.execute("UPDATE survey_census_segments SET result=? WHERE run=? AND id=?", (encode(result), run, key))
            db.execute("DELETE FROM survey_census_initial WHERE run=? AND id=?", (run, key))

    def census_frame(self, run, owner, pose, capture):
        from street_view_geometry import pose_id
        key = pose_id(pose)
        with self.write(run, owner, running=True) as db:
            cached = db.execute("SELECT digest FROM survey_census_frames WHERE run=? AND pose=?", (run,key)).fetchone()
        if cached:
            if not cached[0]:
                return None
            saved = self.frontage_photo(run, cached[0])
            if saved:
                return ("png" if saved.startswith(b"\x89PNG") else "jpg"), saved
        photo = capture()
        with self.write(run, owner, running=True) as db:
            digest = sha256(photo[1]).hexdigest() if photo else None
            if photo:
                path = self.evidence / run / "frontage" / digest
                if self.frontage_photo(run, digest) is None:
                    atomic_bytes(path, photo[1])
            db.execute("INSERT OR REPLACE INTO survey_census_frames VALUES(?,?,?)", (run,key,digest))
        return photo

    def add_tile_inventory(self, run, owner, seq, inventory):
        with self.write(run, owner, running=True) as db:
            old = parsed(db.execute("SELECT proposals FROM survey_tiles WHERE run=? AND seq=?", (run,seq)).fetchone()[0])
            if not any(h.get("censusInventory") for h in old):
                db.execute("UPDATE survey_tiles SET proposals=? WHERE run=? AND seq=?", (encode([*old,*inventory]),run,seq))

    def frontage_photo(self, run, digest):
        if not re.fullmatch(r"hs-[0-9a-f]{32}", run) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            return None
        try:
            raw = (self.evidence / run / "frontage" / digest).read_bytes()
        except OSError:
            return None
        return raw if sha256(raw).hexdigest() == digest else None

    def tiles(self, run):
        with closing(self.connect()) as db:
            return {row["seq"]: parsed(row["proposals"]) for row in db.execute(
                "SELECT seq,proposals FROM survey_tiles WHERE run=? ORDER BY seq", (run,))}

    def save_tile(self, run, owner, index, proposals):
        with self.write(run, owner, running=True) as db:
            db.execute("INSERT INTO survey_tiles VALUES (?,?,?)", (run, index, encode(proposals)))

    def houses(self, run):
        with closing(self.connect()) as db:
            return db.execute("SELECT * FROM survey_houses WHERE run=? ORDER BY seq", (run,)).fetchall()

    def house_shots(self, run, house):
        with closing(self.connect()) as db:
            return db.execute("SELECT * FROM survey_shots WHERE run=? AND house=? ORDER BY seq", (run, house)).fetchall()

    def prepare_shot(self, run, owner, house, index, role, pose, search=None, reason=None, *, version=1, trigger=None):
        with self.write(run, owner, running=True) as db:
            row = self.run_row(db, run)
            if row["phase"] != ("capture" if index == 1 else "read"):
                raise Interrupted
            if index == 1:
                first = db.execute("SELECT id,target FROM survey_houses WHERE run=? AND capture_done=0 ORDER BY seq LIMIT 1", (run,)).fetchone()
                if not first or first["id"] != house or parsed(first["target"]).get("outlineVersion", 1) != version:
                    raise Interrupted
            if not row["adaptive_stage"] and index > row["attempt_limit"]:
                raise RuntimeError("This batch has reached its photo limit.")
            db.execute("""INSERT INTO survey_shots (run,house,seq,role,pose,search,state,outline_version,trigger_reason)
                          VALUES (?,?,?,?,?,?,?,?,?)""",
                       (run, house, index, role, encode(pose), encode(search), reason or "planned", version, trigger))

    def save_photo(self, run, owner, house, index, extension, raw, *, capture_source=None):
        filename = f"{house}-{index}.{extension}" if raw else None
        with self.write(run, owner, running=True) as db:
            if raw:
                file = self.evidence / run / "photos" / filename
                if file.exists():
                    raw = file.read_bytes()
                else:
                    atomic_bytes(file, raw)
            digest = sha256(raw).hexdigest() if raw else None
            db.execute("""UPDATE survey_shots SET filename=?,digest=?,state=?,scanned=?
                          WHERE run=? AND house=? AND seq=? AND state='planned'""",
                       (filename, digest, "captured" if raw else "no_image", time(), run, house, index))
            if capture_source:
                db.execute("""UPDATE survey_shots SET search=json_set(search,'$.captureSource',?)
                              WHERE run=? AND house=? AND seq=?""", (capture_source, run, house, index))

    def recovered_photo(self, run, house, index):
        for extension in ("png", "jpg"):
            path = self.evidence / run / "photos" / f"{house}-{index}.{extension}"
            if path.is_file():
                return extension, path.read_bytes()
        return None

    def photo(self, run, filename, *, digest=None):
        if digest is None:
            with closing(self.connect()) as db:
                row = db.execute("SELECT digest FROM survey_shots WHERE run=? AND filename=?", (run, filename)).fetchone()
                digest = row[0] if row else None
        if not digest:
            return None
        try:
            raw = (self.evidence / run / "photos" / filename).read_bytes()
        except OSError:
            return None
        return raw if sha256(raw).hexdigest() == digest else None

    def save_openings(self, run, owner, house, index, result):
        with self.write(run, owner) as db:
            db.execute("UPDATE survey_shots SET openings=? WHERE run=? AND house=? AND seq=?",
                       (encode(result), run, house, index))

    def finish_capture(self, run, owner, house, entrance):
        with self.write(run, owner) as db:
            db.execute("UPDATE survey_houses SET capture_done=1, entrance=? WHERE run=? AND id=?", (encode(entrance), run, house))

    def save_reading(self, run, owner, house, index, result, *, zoom=None, crop=None):
        with self.write(run, owner) as db:
            if self.run_row(db, run)["phase"] != "read":
                raise RuntimeError("OCR cannot checkpoint before the complete first pass")
            if zoom is not None:
                shot = db.execute("SELECT digest FROM survey_shots WHERE run=? AND house=? AND seq=?",
                                  (run, house, index)).fetchone()
                if not shot or not shot["digest"]:
                    raise Interrupted
                result = {**result, "zoom": self._zoom_evidence(run, house, index, shot["digest"], zoom, crop)}
            db.execute("UPDATE survey_shots SET reading=? WHERE run=? AND house=? AND seq=?",
                       (encode(result), run, house, index))

    def finish_reading(self, run, owner, house, result, entrance, *, lesson=None, crop=None, reading=None, first_round=False):
        with self.write(run, owner) as db:
            self._write_reading(db, run, house, result, entrance, lesson=lesson, reading=reading, crop=crop)
            if first_round:
                db.execute("UPDATE survey_houses SET gate_result=? WHERE run=? AND id=?", (encode(result), run, house))

    def _write_reading(self, db, run, house, result, entrance, *, lesson=None, crop=None, reading=None):
        if reading:
            shot = db.execute("SELECT digest FROM survey_shots WHERE run=? AND house=? AND seq=?",
                              (run, house, result["attempt"])).fetchone()
            if not shot or not shot["digest"]:
                raise Interrupted
            if lesson:
                db.execute("""INSERT OR IGNORE INTO survey_camera_lessons(run,house,seq,surface,cue,method,digest)
                              VALUES(?,?,?,?,?,?,?)""", (run, house, result["attempt"], *lesson, shot["digest"]))
            if crop:
                zoom = {"reason": result["reason"], "literal": reading["literal"], "model": result["model"],
                        "captureSource": result["captureSource"], "streetMarking": result.get("streetMarking"),
                        **({"inscription": result["inscription"]} if result.get("inscription") else {})}
                reading = {**reading, "zoom": self._zoom_evidence(run, house, result["attempt"], shot["digest"], zoom, crop)}
            db.execute("UPDATE survey_shots SET reading=? WHERE run=? AND house=? AND seq=?",
                       (encode(reading), run, house, result["attempt"]))
        db.execute("UPDATE survey_houses SET read_done=1, result=?, entrance=? WHERE run=? AND id=?",
                   (encode(result), encode(entrance), run, house))
        active = sync_house(db, run, house)
        if not result.get("predictionVerificationBatch"):
            settle_uses(db, run, house, "confirmed" if active else "unverified", result.get("reason"))

    def dispatch_saved_review(self, run, kind):
        with self.write() as db:
            if self.run_row(db, run)["state"] != "completed":
                raise SurveyError("survey_active", "Wait for the survey to finish before rechecking photos.", 409)
            db.execute("INSERT INTO survey_requests VALUES (?,?,1) ON CONFLICT(run,kind) DO UPDATE SET count=count+1",
                       (run, kind))

    def _zoom_evidence(self, run, house, attempt, source_digest, record, evidence, *, detail_frame=None):
        saved = {**record, "sourceDigest": source_digest, "updatedAt": time()}
        if detail_frame:
            detail_hash = sha256(detail_frame).hexdigest()
            atomic_bytes(self.evidence / run / "frontage" / detail_hash, detail_frame)
            saved["detail"] = {**record["detail"], "sha256": detail_hash}
        if evidence:
            digest = sha256(evidence).hexdigest()
            filename = f"{house}-{attempt}-{digest[:24]}.png"
            atomic_bytes(self.evidence / run / "zoom" / filename, evidence)
            saved.update(filename=filename, digest=digest)
        return saved

    def save_zoom(self, run, house, attempt, record, evidence, *, corrected_reading=None, verified_result=None,
                  detail_frame=None):
        with self.write() as db:
            if self.run_row(db, run)["state"] != "completed":
                raise SurveyError("survey_active", "Wait for the survey to finish before rechecking photos.", 409)
            shot = db.execute("SELECT reading,digest FROM survey_shots WHERE run=? AND house=? AND seq=?",
                              (run, house, attempt)).fetchone()
            if not shot or not shot["digest"]:
                raise SurveyError("missing_evidence", "The original photo was not found.", 404)
            reading = parsed(shot["reading"]) or {}
            prior = reading.get("zoom") or {}
            if prior.get("reason") == "confirmed":
                return
            result = parsed(db.execute("SELECT result FROM survey_houses WHERE run=? AND id=?", (run, house)).fetchone()[0]) or {}
            old_prefix, shot_prefix = verified_prefix(result), verified_prefix(prior)
            literal = compare_literal(plate_literal(record.get("literal"))) if record["reason"] == "confirmed" else None
            prefix = verified_prefix(verified_result) if record["reason"] == "partial_plate" else None
            if record["reason"] == "confirmed" and (not literal or (verified_result and
                    literal != compare_literal(plate_literal(verified_result.get("plate"))))):
                return
            if record["reason"] == "partial_plate" and (not evidence or not prefix or prefix != verified_prefix(record)):
                return
            observed = literal or prefix
            if shot_prefix and (not observed or not observed.startswith(shot_prefix) or prefix == shot_prefix):
                return
            if old_prefix and observed and not observed.startswith(old_prefix):
                return
            plate = compare_literal(plate_literal(result.get("plate")))
            if plate and observed and ((literal and literal != plate) or (prefix and not plate.startswith(prefix))):
                return

            saved = self._zoom_evidence(run, house, attempt, shot["digest"], record, evidence, detail_frame=detail_frame)
            db.execute("UPDATE survey_shots SET reading=? WHERE run=? AND house=? AND seq=?",
                       (encode({**(corrected_reading or reading), "zoom": saved}), run, house, attempt))
            if not plate and (literal or (prefix and prefix != old_prefix)):
                updated = verified_result or {"plate": saved["literal"], "reason": "confirmed", "attempt": attempt,
                            "box": reading.get("box"), "source": "zoom", "previous": result}
                if prefix:
                    updated = {**result, **updated}
                db.execute("UPDATE survey_houses SET result=? WHERE run=? AND id=?", (encode(updated), run, house))
            sync_house(db, run, house)

    def zoom_photo(self, run, filename):
        with closing(self.connect()) as db:
            row = db.execute("""SELECT json_extract(reading,'$.zoom.digest') FROM survey_shots
                                 WHERE run=? AND json_extract(reading,'$.zoom.filename')=?""", (run, filename)).fetchone()
            if row is None:
                row = db.execute("""SELECT json_extract(p.value,'$.digest')
                    FROM survey_prediction_checks c, json_each(c.evidence) p
                    WHERE c.run=? AND json_extract(p.value,'$.filename')=? LIMIT 1""", (run, filename)).fetchone()
        if row:
            try:
                raw = (self.evidence / run / "zoom" / filename).read_bytes()
                if sha256(raw).hexdigest() == row[0]:
                    return raw
            except OSError:
                pass
        return None

    def save_review(self, run, house, record, expected):
        with self.write() as db:
            row = self.run_row(db, run)
            if row["state"] != "completed":
                raise SurveyError("survey_active", "Wait for the survey to finish before saving a manual review.", 409)
            if db.execute("SELECT 1 FROM survey_houses WHERE run=? AND id=?", (run, house)).fetchone() is None:
                raise SurveyError("unknown_house", "Evidence for this home was not found.", 404)
            prior = db.execute("SELECT id,record FROM survey_reviews WHERE run=? AND house=? ORDER BY id DESC LIMIT 1",
                               (run, house)).fetchone()
            if prior and prior["record"] == encode(record):
                return prior["id"]
            if (prior["id"] if prior else None) != expected:
                raise SurveyError("review_changed", "This home has a newer review. Refresh before saving.", 409)
            record_id = db.execute("INSERT INTO survey_reviews (run,house,record,created) VALUES (?,?,?,?)",
                                   (run, house, encode(record), time())).lastrowid
            sync_house(db, run, house)
            return record_id

    def replay_reviews(self, registry, slots):
        with closing(self.connect()) as db:
            rows = db.execute("""SELECT slot, record, updated FROM survey_replay_reviews
                                 WHERE registry=? AND slot IN (SELECT value FROM json_each(?))""",
                              (registry, encode(list(slots))))
            return {row["slot"]: {**parsed(row["record"]), "updatedAt": row["updated"]} for row in rows}

    def save_replay_review(self, registry, slot, record):
        with self.write() as db:
            db.execute("""INSERT INTO survey_replay_reviews (registry,slot,record,updated) VALUES (?,?,?,?)
                          ON CONFLICT (registry,slot) DO UPDATE SET record=excluded.record, updated=excluded.updated
                          WHERE survey_replay_reviews.record<>excluded.record""",
                       (registry, slot, encode(record), time()))
            updated, = db.execute("SELECT updated FROM survey_replay_reviews WHERE registry=? AND slot=?",
                                  (registry, slot)).fetchone()
        return {**record, "updatedAt": updated}

    def replay_rechecks(self, registry, slots):
        with closing(self.connect()) as db:
            rows = db.execute("""SELECT slot, record, updated FROM survey_replay_rechecks
                                 WHERE registry=? AND slot IN (SELECT value FROM json_each(?))""",
                              (registry, encode(list(slots))))
            return {row["slot"]: {**parsed(row["record"]), "updatedAt": row["updated"]} for row in rows}

    def save_replay_recheck(self, registry, slot, record):
        updated = time()
        with self.write() as db:
            db.execute("""INSERT INTO survey_replay_rechecks (registry,slot,record,updated) VALUES (?,?,?,?)
                          ON CONFLICT (registry,slot) DO UPDATE SET record=excluded.record, updated=excluded.updated
                          WHERE survey_replay_rechecks.updated <= excluded.updated""",
                       (registry, slot, encode(record), updated))
            saved, updated = db.execute("SELECT record,updated FROM survey_replay_rechecks WHERE registry=? AND slot=?",
                                        (registry, slot)).fetchone()
        return {**parsed(saved), "updatedAt": updated}

    def summary(self, row):
        return {"id": row["id"], "source": row["source"], "phase": row["phase"], "state": row["state"],
                "createdAt": row["created"], "updatedAt": row["updated"], "parentId": row["parent"],
                "outlineEpoch": row["outline_epoch"], "attemptLimit": None if row["adaptive_stage"] else row["attempt_limit"],
                "adaptive": bool(row["adaptive_stage"]), "readRound": row["read_round"],
                "evidenceUrl": f"{EVIDENCE_URL}{row['id']}/index.html" if row["state"] == "completed" else None}

    def recent(self, source=None):
        with closing(self.connect()) as db:
            rows = db.execute("""SELECT r.* FROM survey_runs r WHERE (? IS NULL OR source=?)
                                 AND NOT EXISTS (SELECT 1 FROM survey_previews p WHERE p.nonce=r.nonce)
                                 ORDER BY created DESC LIMIT 24""", (source, source))
            return [self.summary(row) for row in rows]

    def archived_evidence(self, registry, address):
        with closing(self.connect()) as db:
            row = db.execute("SELECT verification FROM survey_registry_evidence WHERE registry=? AND address_id=?",
                             (str(registry.resolve()), address)).fetchone()
        if not row:
            return None
        verified = parsed(row[0])
        return {"addressId": address, "archived": True, "entrance": verified.get("entrance"),
                "geometry": verified.get("footprint"), "proof": verified["surveyProof"]}

    @staticmethod
    def _verification_snapshot(db, run, run_state):
        batch = db.execute("SELECT * FROM survey_prediction_batches WHERE run=? ORDER BY created DESC LIMIT 1",
                           (run,)).fetchone()
        if batch is None:
            return None, {}
        state = "complete" if batch["finished"] is not None else run_state
        tracker = {"id": batch["id"], "state": state, "status": state, "total": 0, "done": 0,
                   "matched": 0, "corrected": 0, "conflict": 0, "unverified": 0,
                   "createdAt": batch["created"], "finishedAt": batch["finished"]}
        latest = {}
        for row in db.execute("""SELECT c.* FROM survey_prediction_checks c JOIN survey_prediction_batches b
                ON b.run=c.run AND b.id=c.batch WHERE c.run=? ORDER BY b.created DESC""", (run,)):
            stage = parsed(row["stage"]) or {}
            check = {"batchId": row["batch"], "expected": row["expected"],
                "prediction": parsed(row["prediction"]), "status": row["status"], "observed": row["observed"],
                "reason": row["reason"], "evidence": parsed(row["evidence"]), "bestAttempt": stage.get("bestAttempt"),
                "observation": stage.get("observation")}
            marker = stage.get("bestRegisteredMarker") or stage.get("registeredMarker") or {}
            if (row["status"] == "unverified" and stage.get("finalDetailOutcome") in ("unlocalized_gate", "wrong_house")
                    and marker.get("attempt") and marker["attempt"] != check["bestAttempt"]):
                source = db.execute("SELECT digest FROM survey_shots WHERE run=? AND house=? AND seq=?",
                                    (run, row["house"], marker["attempt"])).fetchone()
                if source and source[0] == marker.get("sourceDigest"):
                    check["lastAttempt"] = check["bestAttempt"]
                    check["bestAttempt"] = marker["attempt"]
                    check["observation"] = " ".join(filter(None, (marker.get("observation"), "The number on the plaque remains unreadable.", check["observation"])))
            if row["house"] in latest:
                latest[row["house"]]["history"].append(check)
            else:
                latest[row["house"]] = {**check, "history": []}
            if row["batch"] == batch["id"]:
                tracker["total"] += 1
                if row["status"] != "pending":
                    tracker["done"] += 1
                    tracker[row["status"]] += 1
        return tracker, latest

    def snapshot(self, run, *, original_gaps=False):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN")
            row = self.run_row(db, run)
            shots, reviews = {}, {}
            for shot in db.execute("SELECT * FROM survey_shots WHERE run=? ORDER BY seq", (run,)):
                url = f"{EVIDENCE_URL}{run}/photos/{shot['filename']}" if shot["filename"] else None
                reading = parsed(shot["reading"])
                zoom = reading.get("zoom") if reading else None
                if zoom and zoom.get("filename"):
                    zoom["photoUrl"] = f"{EVIDENCE_URL}{run}/zoom/{zoom['filename']}"
                if zoom and (detail := zoom.get("detail")) and detail.get("sha256"):
                    zoom["detailUrl"] = f"{EVIDENCE_URL}{run}/frontage/{detail['sha256']}"
                shots.setdefault(shot["house"], []).append({
                    "attempt": shot["seq"], "role": shot["role"], "state": shot["state"], "pose": parsed(shot["pose"]),
                    "outlineVersion": shot["outline_version"], "trigger": shot["trigger_reason"],
                    "search": parsed(shot["search"]), "filename": shot["filename"], "photoUrl": url, "sha256": shot["digest"],
                    "capturedAt": shot["scanned"], "openings": parsed(shot["openings"]), "reading": reading})
            for review in db.execute("SELECT * FROM survey_reviews WHERE run=? ORDER BY id", (run,)):
                reviews.setdefault(review["house"], []).append({"id": review["id"], "at": review["created"], **parsed(review["record"])})
            activity = None
            if row["state"] == "running" and row["lease_until"] and row["lease_until"] > time():
                activity = db.execute("""SELECT house AS houseId, action FROM survey_camera_activity
                                         WHERE run=? AND lease=?""", (run, row["lease_owner"])).fetchone()
            camera_steps, camera_usage = self._camera_snapshots(db, run, shots)
            camera_events = {}
            for event in db.execute("SELECT id,house,kind,detail FROM survey_camera_events WHERE run=? ORDER BY id", (run,)):
                camera_events.setdefault(event["house"], []).append(
                    {"id": event["id"], "kind": event["kind"], **parsed(event["detail"])})
            houses = []
            tracker, checks = self._verification_snapshot(db, run, row["state"])
            reflections = lesson_snapshots(db, run)
            for house in db.execute("SELECT * FROM survey_houses WHERE run=? ORDER BY seq", (run,)):
                key = house["id"]
                houses.append({"outlineVersion": 1, **parsed(house["target"]), "order": house["seq"], "entrance": parsed(house["entrance"]),
                               "captureDone": bool(house["capture_done"]), "readDone": bool(house["read_done"]),
                               "result": parsed(house["result"]), "gateResult": parsed(house["gate_result"]),
                               "shots": shots.get(key, []), "reviews": reviews.get(key, []),
                               "predictionVerification": checks.get(key),
                               **({"cameraSteps": camera_steps[key]} if key in camera_steps else {}),
                               **({"cameraEvents": camera_events[key]} if key in camera_events else {}),
                               **({"cameraUsage": camera_usage[key]} if key in camera_usage else {}),
                               **reflections.get(key, {"cameraReflection": None, "cameraReflectionStatus": None}),
                               "evidenceUrl": f"{EVIDENCE_URL}{run}/houses/{key}.html" if row["state"] == "completed" else None})
                houses[-1]["effective"] = effective_result(houses[-1])
            usage = dict(db.execute("SELECT kind,count FROM survey_requests WHERE run=?", (run,)).fetchall())
            census_usage = [dict(record) for record in db.execute(
                """SELECT kind,model,requests,input_tokens AS inputTokens,cached_tokens AS cachedInputTokens,
                   output_tokens AS outputTokens FROM survey_census_usage WHERE run=? ORDER BY kind,model""", (run,))]
            preview = db.execute("SELECT 1 FROM survey_previews WHERE nonce=?", (row["nonce"],)).fetchone()
            partition = {}
            if row["phase"] == "partition":
                checkpoints = tuple((tile["seq"], tile["proposals"]) for tile in db.execute(
                    "SELECT seq,proposals FROM survey_tiles WHERE run=? ORDER BY seq", (run,)))
                partition["partition"] = partition_preview(row["source"], row["area"], row["start"], checkpoints)
                parts = list(db.execute("SELECT id,result FROM survey_census_segments WHERE run=? ORDER BY id", (run,)))
                if parts:
                    from house_survey_census_preview import census_preview

                    done = tuple((part["id"], part["result"]) for part in parts if part["result"] is not None)
                    preliminary = partition["partition"]
                    partition["partition"] = {
                        **preliminary, "segments": {"total": len(parts), "done": len(done)},
                        "outlines": census_preview(row["area"], row["start"], checkpoints, done, preliminary),
                    }
                tile_count = len(checkpoints)
                if parts and len(done) == len(parts) and row["source"] == "google":
                    reviews_done = db.execute("SELECT count(*) FROM survey_roof_checks WHERE run=?", (run,)).fetchone()[0]
                    partition["partition"]["roofReviews"] = reviews_done
            else:
                tile_count = db.execute("SELECT count(*) FROM survey_tiles WHERE run=?", (run,)).fetchone()[0]
            gaps = parsed(row["gaps"]) if original_gaps else mapped_gaps(row["area"], row["gaps"])
            roof_plan = db.execute("""SELECT summary FROM survey_roof_plans WHERE run=?
                AND NOT EXISTS (SELECT 1 FROM survey_edits WHERE run=survey_roof_plans.run)""", (run,)).fetchone()
            newer = db.execute("""SELECT s.run FROM survey_roof_inputs i JOIN survey_roof_plans s ON s.run=i.run
                JOIN survey_runs r ON r.id=s.run WHERE i.source_run=? AND r.phase!='partition'
                AND r.state!='cancelled' ORDER BY r.updated DESC LIMIT 1""", (run,)).fetchone()
            return {**self.summary(row), **({"revisedBoundaryRun": newer[0]} if newer else {}),
                    **({"roofSummary": parsed(roof_plan[0])} if roof_plan and row["phase"] != "partition" else {}), **partition, "predictionVerification": tracker, "selection": parsed(row["area"]), "start": parsed(row["start"]), "previewOnly": bool(preview),
                    "revisions": [r[0] for r in db.execute("SELECT id FROM survey_runs WHERE parent=? ORDER BY created", (run,))],
                    "problem": parsed(row["problem"]), "gaps": gaps, "usage": usage, "houses": houses,
                    "boundaryUsage": census_usage, "cameraActivity": dict(activity) if activity else None,
                    **({"previewRequestId": row["nonce"]} if preview else {}),
                    "progress": {"total": len(houses), "captured": sum(h["captureDone"] for h in houses),
                                 "gateRead": sum(h["gateResult"] is not None for h in houses),
                                 "read": sum(h["readDone"] for h in houses), "tiles": tile_count}}
