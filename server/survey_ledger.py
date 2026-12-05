"""Persistent work, checkpoints and dispatch counts for a bounded Google survey campaign."""
import hashlib
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from time import time
from uuid import uuid4

from address_resolver import registry_path
from google_survey_capture import SurveyPause


PROVIDERS = {"static": "google", "metadata": "google", "preview": "google", "vision": "openai", "agent": "openai"}
LIMIT = 300
LEASE_SECONDS = 180
INTERACTIVE_SELECTION = "json_extract(jobs.spec, '$.kind') = 'selection' AND json_extract(jobs.spec, '$.doorFirst') = 1"
STREET_FRONTAGE = "json_extract(jobs.spec, '$.kind') = 'frontage'"
STOP_REASONS = {"user_paused", "parent_paused", "global_hold"}


class SurveyHeld(ValueError):
    """An explicit resume was attempted while the service is paused."""


class SurveyActive(ValueError):
    """A running or scheduled job cannot be removed from the progress list."""


def ledger_path():
    # An isolated address registry still shares the campaign's request limit.
    default = Path(__file__).resolve().parents[1] / ".addresses" / "google-survey.sqlite3"
    return Path(os.environ.get("ALAMAT_SURVEY_DB") or default)


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


class Ledger:
    def __init__(self, path=None, namespace=None):
        self.path = Path(path or ledger_path())
        self.namespace = str(Path(namespace or registry_path()).resolve())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db:
            db.executescript("""
              PRAGMA journal_mode=WAL;
              CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, namespace TEXT NOT NULL, spec TEXT NOT NULL, state TEXT NOT NULL,
                owner TEXT, lease REAL, reason TEXT, progress TEXT NOT NULL DEFAULT '',
                result TEXT, created REAL NOT NULL, updated REAL NOT NULL);
              CREATE INDEX IF NOT EXISTS jobs_ready ON jobs(namespace, state, updated);
              CREATE TABLE IF NOT EXISTS segments (
                job TEXT NOT NULL, seq INTEGER NOT NULL, span TEXT NOT NULL, work TEXT NOT NULL DEFAULT '{}',
                result TEXT, PRIMARY KEY(job,seq));
              CREATE TABLE IF NOT EXISTS requests (
                job TEXT NOT NULL, provider TEXT NOT NULL, kind TEXT NOT NULL, stamp REAL NOT NULL);
              CREATE INDEX IF NOT EXISTS requests_provider ON requests(provider);
              CREATE INDEX IF NOT EXISTS requests_job ON requests(job);
              CREATE TABLE IF NOT EXISTS reviews (
                job TEXT NOT NULL, address TEXT NOT NULL, passed INTEGER NOT NULL, PRIMARY KEY(job,address));
              CREATE TABLE IF NOT EXISTS survey_holds (namespace TEXT PRIMARY KEY);
              CREATE TABLE IF NOT EXISTS survey_control_versions (
                namespace TEXT PRIMARY KEY, version INTEGER NOT NULL, last_stop INTEGER NOT NULL);
              CREATE TABLE IF NOT EXISTS survey_job_stops (job TEXT PRIMARY KEY, version INTEGER NOT NULL);
              CREATE TABLE IF NOT EXISTS survey_hidden_progress (job TEXT NOT NULL PRIMARY KEY);
              CREATE TABLE IF NOT EXISTS survey_household_revisions (
                namespace TEXT NOT NULL, street TEXT NOT NULL, revision INTEGER NOT NULL,
                digest TEXT NOT NULL, data TEXT NOT NULL, updated REAL NOT NULL,
                PRIMARY KEY(namespace, street, revision));
              CREATE TABLE IF NOT EXISTS survey_household_observations (
                namespace TEXT NOT NULL, street TEXT NOT NULL, slot TEXT NOT NULL,
                job TEXT NOT NULL, source TEXT NOT NULL, observed_on TEXT NOT NULL,
                label TEXT NOT NULL, observation TEXT NOT NULL, photos TEXT NOT NULL,
                PRIMARY KEY(namespace, street, slot, job, source));
              CREATE TABLE IF NOT EXISTS survey_plate_contexts (
                namespace TEXT NOT NULL, street TEXT NOT NULL, frame TEXT NOT NULL,
                data TEXT NOT NULL, PRIMARY KEY(namespace, street, frame));
              CREATE TABLE IF NOT EXISTS survey_photo_feedback (
                revision INTEGER PRIMARY KEY AUTOINCREMENT, job TEXT NOT NULL, photo TEXT NOT NULL,
                action TEXT NOT NULL, literal TEXT, note TEXT NOT NULL, reviewed_at REAL NOT NULL,
                camera TEXT);
              CREATE INDEX IF NOT EXISTS survey_photo_feedback_latest
                ON survey_photo_feedback(job, photo, revision);
              CREATE TABLE IF NOT EXISTS survey_photo_retakes (
                id TEXT PRIMARY KEY, job TEXT NOT NULL, parent_photo TEXT NOT NULL,
                pose TEXT NOT NULL, digest TEXT NOT NULL, reading TEXT NOT NULL, created REAL NOT NULL);
              CREATE INDEX IF NOT EXISTS survey_photo_retakes_job ON survey_photo_retakes(job, created);
            """)
        # Older installations persisted a hold without fencing jobs that had already hit a quota.
        with self.write() as db:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(survey_photo_feedback)")}
            if "camera" not in columns:
                db.execute("ALTER TABLE survey_photo_feedback ADD COLUMN camera TEXT")
            if self.is_held(db) and not self.control_version(db)[0]:
                self.protect_paused_jobs(db)
                self.changed(db, stop_all=True)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def write(self):
        with closing(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            with db:
                yield db

    def identity(self, spec):
        if spec.get("kind") == "frontage":
            spec = {k: spec[k] for k in ("kind", "street", "postcode", "revision")}
        return "gs-" + hashlib.sha256(encode([1, self.namespace, spec]).encode()).hexdigest()[:32]

    def submit(self, spec):
        return self.create_in(None, spec)

    def create_in(self, db, spec):
        if db is None:
            with self.write() as conn:
                return self.create_in(conn, spec)
        key = self.identity(spec)
        held = self.is_held(db)
        db.execute("INSERT OR IGNORE INTO jobs(id,namespace,spec,state,reason,created,updated) VALUES(?,?,?,?,?,?,?)",
                   (key, self.namespace, encode(spec), "paused" if held else "queued",
                    "global_hold" if held else None, time(), time()))
        return key

    def get(self, job):
        with closing(self.connect()) as db:
            row = db.execute("SELECT * FROM jobs WHERE namespace=? AND id=?", (self.namespace, job)).fetchone()
        if not row:
            raise ValueError("调查任务不存在。")
        return dict(row)

    def photo_feedback(self, job):
        """Latest review for each photo in a job, without requesting image bytes."""
        with closing(self.connect()) as db:
            rows = db.execute("""SELECT photo, revision, action, literal, note, reviewed_at, camera FROM survey_photo_feedback
                WHERE job=? ORDER BY revision""", (job,)).fetchall()
        return {row["photo"]: {"revision": row["revision"], "action": row["action"],
                                "literal": row["literal"], "note": row["note"],
                                "camera": json.loads(row["camera"]) if row["camera"] else None,
                                "reviewedAt": row["reviewed_at"]} for row in rows}

    def photo_retakes(self, job):
        with closing(self.connect()) as db:
            rows = db.execute("""SELECT id,parent_photo,pose,digest,reading,created FROM survey_photo_retakes
                WHERE job=? ORDER BY created,id""", (job,)).fetchall()
        return [{"id": row["id"], "parentPhoto": row["parent_photo"], "pose": json.loads(row["pose"]),
                 "digest": row["digest"], "read": json.loads(row["reading"]), "created": row["created"]}
                for row in rows]

    def photo_retake(self, job, retake_id):
        with closing(self.connect()) as db:
            row = db.execute("""SELECT id,parent_photo,pose,digest,reading,created FROM survey_photo_retakes
                WHERE job=? AND id=?""", (job, retake_id)).fetchone()
        return ({"id": row["id"], "parentPhoto": row["parent_photo"], "pose": json.loads(row["pose"]),
                 "digest": row["digest"], "read": json.loads(row["reading"]), "created": row["created"]}
                if row else None)

    def save_photo_retake(self, job, parent_photo, pose, digest, reading):
        retake_id = hashlib.sha256(encode([job, parent_photo, pose, digest]).encode()).hexdigest()[:20]
        with self.write() as db:
            if not db.execute("SELECT 1 FROM jobs WHERE id=? AND namespace=?", (job, self.namespace)).fetchone():
                raise ValueError("调查任务不存在。")
            db.execute("""INSERT OR IGNORE INTO survey_photo_retakes
                (id,job,parent_photo,pose,digest,reading,created) VALUES(?,?,?,?,?,?,?)""",
                (retake_id, job, parent_photo, encode(pose), digest, encode(reading), time()))
        return retake_id

    def add_retake_candidate(self, job, photo, digest, role, candidate):
        with self.write() as db:
            db.execute("""UPDATE survey_photo_retakes SET reading=json_set(reading, '$.visualCandidates', json(?))
                WHERE job=? AND id=? AND digest=? AND json_extract(reading, '$.surveyRole') IS ?
                AND coalesce(json_array_length(reading, '$.marks'),0)=0
                AND coalesce(json_array_length(reading, '$.unlocatedMarks'),0)=0
                AND coalesce(json_array_length(reading, '$.visualCandidates'),0)=0""",
                       (encode([candidate]), job, photo, digest, role))

    def save_photo_feedback(self, job, photo, revision, action, literal, note, camera=None):
        with self.write() as db:
            if not db.execute("SELECT 1 FROM jobs WHERE id=? AND namespace=?", (job, self.namespace)).fetchone():
                raise ValueError("调查任务不存在。")
            latest = db.execute("""SELECT revision FROM survey_photo_feedback WHERE job=? AND photo=?
                ORDER BY revision DESC LIMIT 1""", (job, photo)).fetchone()
            if (latest["revision"] if latest else None) != revision:
                return {"status": "stale"}
            added = db.execute("""INSERT INTO survey_photo_feedback
                (job, photo, action, literal, note, reviewed_at, camera) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (job, photo, action, literal, note, time(), encode(camera) if camera else None))
            return {"status": "saved", "revision": added.lastrowid, "action": action,
                    "literal": literal, "note": note, "camera": camera}

    def active(self):
        with closing(self.connect()) as db:
            rows = db.execute("""SELECT id,spec,state FROM jobs WHERE namespace=? AND state IN
                ('queued','running','waiting','paused') AND (state!='paused' OR id NOT IN
                (SELECT job FROM survey_hidden_progress)) ORDER BY created DESC""", (self.namespace,)).fetchall()
        return [(r["id"],json.loads(r["spec"]),r["state"]) for r in rows]

    def delete_progress(self, job):
        # Request totals and verified addresses can still refer to the original job.
        with self.write() as db:
            row = db.execute("SELECT state FROM jobs WHERE id=? AND namespace=?", (job, self.namespace)).fetchone()
            if not row:
                raise ValueError("调查任务不存在。")
            if row["state"] not in ("paused", "complete"):
                raise SurveyActive("请先暂停这项调查，再删除进度。")
            if db.execute("INSERT OR IGNORE INTO survey_hidden_progress VALUES(?)", (job,)).rowcount:
                self.changed(db)

    def activity(self):
        """A single read snapshot. Monitoring never claims work or reconstructs evidence."""
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            held = self.is_held(db)
            version, last_stop = self.control_version(db)
            jobs = db.execute("""WITH visible AS (
                SELECT id, state, reason, progress, updated,
                    json_extract(spec,'$.kind') AS kind, json_extract(spec,'$.street') AS street,
                    json_extract(spec,'$.number') AS number
                FROM jobs WHERE namespace=? AND (state IN ('running','queued','waiting') OR id NOT IN
                    (SELECT job FROM survey_hidden_progress)))
                SELECT id AS jobId, state, reason, progress, updated, kind, street, number
                FROM visible WHERE state!='complete' OR id IN
                    (SELECT id FROM visible WHERE state='complete' ORDER BY updated DESC,id LIMIT 6)
                ORDER BY CASE state WHEN 'running' THEN 0 WHEN 'queued' THEN 1 WHEN 'waiting' THEN 2
                    WHEN 'paused' THEN 3 ELSE 4 END, updated DESC, id""", (self.namespace,)).fetchall()
            hidden_paused = [row["id"] for row in db.execute("""SELECT id FROM jobs
                JOIN survey_hidden_progress ON job=id WHERE namespace=? AND state='paused'""", (self.namespace,))]
            summaries = []
            for row in jobs:
                job = row["jobId"]
                rollup = [job]
                if row["kind"] == "area":
                    children = self.children(db, job)
                    total = len(children)
                    rollup.extend(set(children))
                    done = db.execute("""SELECT count(*) FROM segments s JOIN jobs c
                        ON c.id=json_extract(s.span,'$.child') WHERE s.job=? AND c.state='complete'""", (job,)).fetchone()[0]
                else:
                    done, total = db.execute("SELECT count(result),count(*) FROM segments WHERE job=?", (job,)).fetchone()
                usage = dict(db.execute("SELECT provider,count(*) FROM requests WHERE job IN ("
                                        + ",".join("?" for _ in rollup) + ") GROUP BY provider", rollup))
                summaries.append({**dict(row), "done": done, "total": total, "google": usage.get("google", 0),
                                  "openai": usage.get("openai", 0), "durable": True})
            return {"held": held, "version": version, "lastStop": last_stop,
                    "jobs": summaries, "hiddenPausedJobIds": hidden_paused}

    def claim(self):
        with self.write() as db:
            if self.is_held(db):
                return None
            now = time()
            for entry in db.execute("SELECT id,owner FROM jobs WHERE namespace=? AND state='running' AND lease>=?",
                                    (self.namespace,now)).fetchall():
                pid = (entry["owner"] or "").partition(":")[0]
                if pid.isdecimal():
                    try:
                        os.kill(int(pid),0)
                    except ProcessLookupError:
                        db.execute("UPDATE jobs SET lease=0 WHERE id=?",(entry["id"],))
                    except PermissionError:
                        pass
            row = db.execute("""SELECT * FROM jobs WHERE namespace=? AND
                (state='queued' OR (state='running' AND lease<?) OR (state='waiting' AND updated<?))
                ORDER BY CASE state WHEN 'waiting' THEN 1 ELSE 0 END, updated LIMIT 1""",
                             (self.namespace, now, now-1)).fetchone()
            if not row:
                return None
            owner = f"{os.getpid()}:{uuid4().hex}"
            db.execute("UPDATE jobs SET state='running',owner=?,lease=?,updated=? WHERE id=?",
                       (owner,now+LEASE_SECONDS,now,row["id"]))
            return row["id"], owner, json.loads(row["spec"])

    def guard(self, db, job, owner):
        row = db.execute("UPDATE jobs SET lease=? WHERE id=? AND namespace=? AND owner=? AND state='running'",
                         (time()+LEASE_SECONDS,job,self.namespace,owner))
        if not row.rowcount:
            raise SurveyPause("detached")

    def reserve(self, job, owner, kind):
        with self.write() as db:
            self.guard(db,job,owner)
            self.charge(db,job,kind)

    def check_new_segment(self, job, owner):
        with self.write() as db:
            self.guard(db, job, owner)
            for provider in ("google", "openai"):
                self.check_remaining(db, job, provider)

    def preview_version(self, job, db=None):
        if db is None:
            with closing(self.connect()) as connection:
                connection.execute("BEGIN")
                return self.preview_version(job, connection)
        row = db.execute("""SELECT s.version,j.state,j.reason FROM jobs j LEFT JOIN survey_job_stops s ON s.job=j.id
                            WHERE j.id=? AND j.namespace=?""", (job, self.namespace)).fetchone()
        blocked = self.is_held(db) or not row or (row["state"] == "paused" and row["reason"] in STOP_REASONS)
        return self.control_version(db)[1], row["version"] if row else None, blocked

    def reserve_preview(self, job, kind, *, separate=False, expected=None):
        if kind!="static":
            raise ValueError("Invalid evidence request.")
        with self.write() as db:
            if self.is_held(db):
                raise SurveyPause("global_hold")
            row = db.execute("SELECT state, reason FROM jobs WHERE namespace=? AND id=?",
                             (self.namespace, job)).fetchone()
            if not row or (row["state"] == "paused" and row["reason"] in STOP_REASONS):
                raise SurveyPause(row["reason"] if row else "detached")
            if expected is not None and self.preview_version(job, db) != expected:
                raise SurveyPause("user_paused")
            self.charge(db,job,"preview" if separate else kind)

    def reserve_manual_preview(self, job, kind):
        """Charge a photo opened explicitly in the local review page, even while auto-survey is held."""
        if kind not in ("static", "metadata"):
            raise ValueError("Invalid photo request.")
        with self.write() as db:
            if not db.execute("SELECT 1 FROM jobs WHERE id=? AND namespace=?", (job, self.namespace)).fetchone():
                raise ValueError("调查任务不存在。")
            self.charge(db, job, "preview" if kind == "static" else "metadata")

    def reserve_manual_vision(self, job):
        """Charge a user-requested retake analysis without resuming the automatic survey."""
        with self.write() as db:
            if not db.execute("SELECT 1 FROM jobs WHERE id=? AND namespace=?", (job, self.namespace)).fetchone():
                raise ValueError("调查任务不存在。")
            self.charge(db, job, "vision")

    @staticmethod
    def is_interactive_selection(db, job):
        return bool(db.execute(f"SELECT {INTERACTIVE_SELECTION} FROM jobs WHERE id=?", (job,)).fetchone()[0])

    @staticmethod
    def campaign_counts(db):
        return dict(db.execute(f"""SELECT requests.provider, count(*) FROM requests
            JOIN jobs ON jobs.id = requests.job
            WHERE NOT COALESCE(({INTERACTIVE_SELECTION}) OR ({STREET_FRONTAGE}), 0)
            GROUP BY requests.provider"""))

    @classmethod
    def check_remaining(cls, db, job, provider):
        if cls.is_interactive_selection(db, job):
            return
        allocation = int(os.environ.get("ALAMAT_SURVEY_TRIAL_LIMIT") or LIMIT)
        if db.execute(f"SELECT {STREET_FRONTAGE} FROM jobs WHERE id=?", (job,)).fetchone()[0]:
            count = db.execute("SELECT count(*) FROM requests WHERE job=? AND provider=?", (job, provider)).fetchone()[0]
            if count >= min(allocation, LIMIT):
                raise SurveyPause(("trial_" if allocation < LIMIT else "") + provider + "_budget")
            return
        if cls.campaign_counts(db).get(provider, 0) >= LIMIT:
            raise SurveyPause(provider+"_budget")
        if allocation < LIMIT and db.execute("SELECT count(*) FROM requests WHERE job=? AND provider=?",
                                             (job,provider)).fetchone()[0] >= allocation:
            raise SurveyPause("trial_"+provider+"_budget")

    @classmethod
    def charge(cls, db, job, kind):
        provider = PROVIDERS[kind]
        cls.check_remaining(db, job, provider)
        db.execute("INSERT INTO requests VALUES(?,?,?,?)", (job,provider,kind,time()))

    def stats(self, job):
        with closing(self.connect()) as db:
            counts = dict(db.execute("SELECT kind,count(*) FROM requests WHERE job=? GROUP BY kind", (job,)))
            interactive = self.is_interactive_selection(db, job)
            frontage = db.execute(f"SELECT {STREET_FRONTAGE} FROM jobs WHERE id=?", (job,)).fetchone()[0]
            totals = (dict(db.execute("SELECT provider,count(*) FROM requests WHERE job=? GROUP BY provider", (job,)))
                      if interactive or frontage else self.campaign_counts(db))
        return counts, {"google": totals.get("google", 0), "openai": totals.get("openai", 0),
                        "limit": None if interactive else LIMIT}

    def transition(self, job, owner, state, *, reason=None, result=None):
        with self.write() as db:
            self.guard(db,job,owner)
            db.execute("UPDATE jobs SET state=?,reason=?,result=COALESCE(?,result),owner=NULL,lease=NULL,updated=? WHERE id=?",
                       (state,reason,encode(result) if result is not None else None,time(),job))

    def is_held(self, db):
        return bool(db.execute("SELECT 1 FROM survey_holds WHERE namespace=?", (self.namespace,)).fetchone())

    def control_version(self, db):
        row = db.execute("SELECT version,last_stop FROM survey_control_versions WHERE namespace=?",
                         (self.namespace,)).fetchone()
        return tuple(row) if row else (0, 0)

    def changed(self, db, *, stop_all=False):
        version, last_stop = self.control_version(db)
        db.execute("INSERT OR REPLACE INTO survey_control_versions VALUES(?,?,?)",
                   (self.namespace, version + 1, version + 1 if stop_all else last_stop))
        return version + 1

    def protect_paused_jobs(self, db):
        db.execute("""UPDATE jobs SET state='paused',reason='global_hold',owner=NULL,lease=NULL,updated=?
            WHERE namespace=? AND state IN ('running','queued','waiting','paused') AND
            (state!='paused' OR COALESCE(reason,'') NOT IN ('user_paused','parent_paused','global_hold'))""",
                   (time(), self.namespace))

    def hold(self, paused):
        # Serialize the stop with enqueue, claim, checkpoints and the reservation for every paid dispatch.
        with self.write() as db:
            if paused == self.is_held(db):
                return
            self.changed(db, stop_all=paused)
            if paused:
                db.execute("INSERT OR IGNORE INTO survey_holds VALUES(?)", (self.namespace,))
                self.protect_paused_jobs(db)
            else:
                db.execute("DELETE FROM survey_holds WHERE namespace=?", (self.namespace,))

    def control(self, job, resume=False, *, automatic=False):
        with self.write() as db:
            row = db.execute("""SELECT json_extract(spec,'$.kind') AS kind, state, reason,
                             id IN (SELECT job FROM survey_hidden_progress) AS hidden
                             FROM jobs WHERE id=? AND namespace=?""",
                             (job, self.namespace)).fetchone()
            if not row:
                raise ValueError("调查任务不存在。")
            if resume:
                if self.is_held(db):
                    if automatic:
                        return
                    raise SurveyHeld("请先开启自动找门牌，再继续这项任务。")
                if row["state"] != "paused" or (automatic and (row["hidden"] or row["reason"] in STOP_REASONS)):
                    return
                if automatic and (row["reason"] or "").endswith("_budget"):
                    provider = "google" if "google" in row["reason"] else "openai"
                    try:
                        self.check_remaining(db, job, provider)
                    except SurveyPause:
                        return
                db.execute("UPDATE jobs SET state='queued',reason=NULL,updated=? WHERE id=? AND state='paused'",
                           (time(),job))
                db.execute("DELETE FROM survey_hidden_progress WHERE job=?", (job,))
            else:
                if row["state"] == "complete" or (row["state"] == "paused" and row["reason"] == "user_paused"):
                    return
                db.execute("""UPDATE jobs SET state='paused',reason='user_paused',owner=NULL,lease=NULL,updated=?
                           WHERE id=? AND state IN ('queued','running','waiting','paused')""",(time(),job))
            version = self.changed(db)
            if not resume:
                db.execute("INSERT OR REPLACE INTO survey_job_stops VALUES(?,?)", (job, version))
            if row["kind"] == "area":
                for child in self.children(db,job):
                    if resume:
                        queued = db.execute("""UPDATE jobs SET state='queued',reason=NULL,updated=? WHERE id=? AND namespace=?
                            AND state='paused' AND reason!='user_paused' AND
                            (?=0 OR id NOT IN (SELECT job FROM survey_hidden_progress)) AND
                            ((?=0 AND reason IN ('parent_paused','global_hold')) OR
                             (reason=? AND reason NOT IN ('parent_paused','global_hold')))""",
                                   (time(), child, self.namespace, automatic, automatic, row["reason"]))
                        if queued.rowcount:
                            db.execute("DELETE FROM survey_hidden_progress WHERE job=?", (child,))
                    else:
                        changed = db.execute("""UPDATE jobs SET state='paused',reason='parent_paused',owner=NULL,lease=NULL,updated=?
                            WHERE id=? AND namespace=? AND state IN ('queued','running','waiting')""",
                                   (time(), child, self.namespace))
                        if changed.rowcount:
                            db.execute("INSERT OR REPLACE INTO survey_job_stops VALUES(?,?)", (child, version))

    def children(self, db, job):
        return [s[0] for s in db.execute("SELECT json_extract(span,'$.child') FROM segments WHERE job=? AND json_type(span,'$.child')='text'",(job,))]

    def tasks(self, job):
        with closing(self.connect()) as db:
            return [dict(r) for r in db.execute("SELECT * FROM segments WHERE job=? ORDER BY seq",(job,))]

    def checkpoint(self, job, owner, seq, work, message, result=None):
        with self.write() as db:
            self.guard(db,job,owner)
            db.execute("UPDATE segments SET work=?, result=COALESCE(?,result) WHERE job=? AND seq=?",
                       (encode(work),encode(result) if result is not None else None,job,seq))
            db.execute("UPDATE jobs SET progress=?,updated=? WHERE id=?",(message,time(),job))
