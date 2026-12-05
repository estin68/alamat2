"""Visual debriefs of verified captures and their use in later camera decisions."""

import json
import logging
import os
from hashlib import sha256
from threading import Event
from time import time
from uuid import uuid4


SCHEMA = """
CREATE TABLE IF NOT EXISTS survey_camera_reflections (
    id INTEGER PRIMARY KEY, run TEXT NOT NULL, house TEXT NOT NULL, seq INTEGER NOT NULL,
    digest TEXT NOT NULL, crop_digest TEXT NOT NULL, surface TEXT NOT NULL, version INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', recipe TEXT, model TEXT,
    contrast_seq INTEGER, contrast_digest TEXT, failures INTEGER NOT NULL DEFAULT 0,
    next_try REAL NOT NULL DEFAULT 0, owner TEXT, updated REAL NOT NULL, report_dirty INTEGER NOT NULL DEFAULT 0,
    UNIQUE(run, house, seq, digest, crop_digest, version),
    FOREIGN KEY(run,house) REFERENCES survey_houses(run,id)
);
CREATE INDEX IF NOT EXISTS survey_reflection_queue ON survey_camera_reflections(status,next_try);
CREATE TABLE IF NOT EXISTS survey_camera_lesson_uses (
    lesson INTEGER NOT NULL REFERENCES survey_camera_reflections(id), run TEXT NOT NULL,
    house TEXT NOT NULL, stage TEXT NOT NULL, batch TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT 'pending', reason TEXT, created REAL NOT NULL,
    PRIMARY KEY(lesson,run,house,stage,batch), FOREIGN KEY(run,house) REFERENCES survey_houses(run,id)
);
"""

# Every transferable value comes from a visual choice in this vocabulary. Neither
# free-form captions nor text visible on a source plaque enters another home's prompt.
MOUNTS = {"gatepost": "两端的固定门柱", "gate_panel": "院门固定面板", "perimeter_wall": "与院门相连的矮墙",
          "door_jamb": "入户门框两侧", "porch_wall": "门廊内侧墙面", "over_door": "入户门上沿",
          "fixed_mailbox": "固定在门柱或墙上的信箱", "unclear": "门面上已有原图定位的固定标记"}
OWNERSHIP = {"gate_continuity": "沿院门的连接件追到本户门柱", "wall_continuity": "沿同一段墙追到本户入口",
             "private_porch": "把门牌与同一户的门廊和入户门一起入镜", "driveway": "沿私家车道核对其唯一院门",
             "unclear": "保留本户入口全景以复核归属"}
TECHNIQUES = {"zoom": "先保留全景，再沿固定牌所在位置放大", "step_sideways": "沿街换到侧面机位后重新对准门口",
              "widen": "拉宽取景，同时保留整个院门与相连墙面", "face_gate": "正对院门，保留两边门柱",
              "look_inside": "越过院门检查门廊内的固定墙面和门框", "native_detail": "在原始分辨率取景并放大局部",
              "no_change": "保留现有机位，对固定牌单独裁切复读"}
OBSTRUCTIONS = {"vehicle": "车辆遮挡", "vegetation": "树木或花草遮挡", "barred_gate": "栅栏遮挡",
                "shadow": "门廊阴影", "cropped": "门柱或墙面超出画面", "wrong_frontage": "之前的画面指向邻户",
                "distant": "门牌在全景中过小", "none": None, "unknown": None}


def _enum(options):
    return {"type": "string", "enum": list(options)}


VISUAL_SCHEMA = {"type": "object", "additionalProperties": False,
                 "properties": {"mount": _enum(MOUNTS), "ownership": _enum(OWNERSHIP),
                                "technique": _enum(TECHNIQUES), "obstruction": _enum(OBSTRUCTIONS),
                                "usable": {"type": "boolean"}},
                 "required": ["mount", "ownership", "technique", "obstruction", "usable"]}


def _json(value):
    return json.loads(value) if value else {}


def sync_house(db, run, house):
    """Queue only a current, attributable full-frame and matching independent crop."""
    row = db.execute("""SELECT h.result,h.target,s.seq,s.digest,s.reading,s.outline_version,
        (SELECT record FROM survey_reviews WHERE run=h.run AND house=h.id AND
         json_extract(record,'$.action')<>'located' ORDER BY id DESC LIMIT 1) review,
        (SELECT created FROM survey_reviews WHERE run=h.run AND house=h.id AND
         json_extract(record,'$.action')<>'located' ORDER BY id DESC LIMIT 1) reviewed
        FROM survey_houses h JOIN survey_runs r ON r.id=h.run AND r.source='google'
        JOIN survey_shots s ON s.run=h.run AND s.house=h.id AND s.seq=json_extract(h.result,'$.attempt')
        WHERE h.run=? AND h.id=? AND s.filename IS NOT NULL""", (run, house)).fetchone()
    active = None
    if row:
        result, review = _json(row["result"]), _json(row["review"])
        zoom = _json(row["reading"]).get("zoom") or {}
        plate = result.get("plate")
        valid_review = (not review or (review.get("action") in ("correct", "corrected") and review.get("literal") == plate)
                        or (review.get("action") == "unreadable" and result.get("predictionVerifiedAt", 0) > row["reviewed"]))
        if (valid_review and plate and result.get("reason") == "confirmed" and result.get("ownershipVerified")
                and result.get("readsAgreed") and result.get("surface") in ("gate", "door")
                and row["outline_version"] == _json(row["target"]).get("outlineVersion", 1)
                and row["digest"] and zoom.get("sourceDigest") == row["digest"] and zoom.get("digest")
                and zoom.get("literal") == plate and zoom.get("filename") and zoom.get("reason") == "confirmed"):
            key = (run, house, row["seq"], row["digest"], zoom["digest"], row["outline_version"])
            db.execute("""INSERT INTO survey_camera_reflections(run,house,seq,digest,crop_digest,version,surface,updated)
                VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(run,house,seq,digest,crop_digest,version) DO UPDATE
                SET status=CASE WHEN recipe IS NOT NULL THEN 'ready' ELSE 'pending' END, owner=NULL, next_try=0
                WHERE status='withdrawn'""", (*key, result["surface"], time()))
            active = db.execute("""SELECT id FROM survey_camera_reflections WHERE run=? AND house=? AND seq=?
                                   AND digest=? AND crop_digest=? AND version=?""", key).fetchone()[0]
    db.execute("""UPDATE survey_camera_reflections SET status='withdrawn',owner=NULL,report_dirty=1,updated=?
                  WHERE run=? AND house=? AND id IS NOT ? AND status<>'withdrawn'""", (time(), run, house, active))
    return active


def bootstrap(db, run=None):
    # Only an explicitly selected archive is backfilled. Future confirmations
    # enqueue themselves; completed unrelated surveys incur no retrospective calls.
    selected = run or os.environ.get("ALAMAT_REFLECT_SURVEY")
    rows = db.execute("""SELECT h.run,h.id FROM survey_houses h JOIN survey_runs r ON r.id=h.run
        WHERE h.run=? AND r.source='google' AND json_extract(h.result,'$.ownershipVerified')=1
        UNION SELECT run,house FROM survey_camera_reflections WHERE status<>'withdrawn'""", (selected,)).fetchall()
    for row in rows:
        sync_house(db, *row)


def settle_uses(db, run, house, outcome, reason=None, *, batch=None):
    if batch is None:
        db.execute("""UPDATE survey_camera_lesson_uses SET outcome=?,reason=? WHERE run=? AND house=? AND batch=''
                      AND outcome='pending'""",
                   (outcome, reason, run, house))
    else:
        db.execute("""UPDATE survey_camera_lesson_uses SET outcome=?,reason=? WHERE run=? AND house=? AND batch=?""",
                   (outcome, reason, run, house, batch))


def camera_guidance(store, run, house, stage):
    """Record which picture-derived methods actually enter this camera's context."""
    with store.write() as db:
        target = db.execute("SELECT target FROM survey_houses WHERE run=? AND id=?", (run, house)).fetchone()
        if not target:
            return []
        street = _json(target[0]).get("street")
        batch = None
        if stage == "reverse":
            batch = db.execute("""SELECT id FROM survey_prediction_batches WHERE run=? AND finished IS NULL""",
                               (run,)).fetchone()
        preferred_surface = "door" if stage == "door" else "gate"
        rows = db.execute("""SELECT l.id,l.surface,l.recipe FROM survey_camera_reflections l JOIN survey_houses h
            ON h.run=l.run AND h.id=l.house WHERE l.status='ready' AND l.house<>?
            ORDER BY (l.run=?) DESC,(json_extract(h.target,'$.street')=?) DESC,(l.surface=?) DESC,
            (SELECT count(*) FROM survey_camera_lesson_uses u WHERE u.lesson=l.id AND
             u.outcome IN ('confirmed','matched','corrected')) DESC,l.updated DESC""", (house, run, street, preferred_surface))
        used, guides = set(), []
        for row in rows:
            recipe = _json(row["recipe"])
            signature = (recipe["mount"], recipe["technique"], recipe["ownership"])
            if signature in used:
                continue
            used.add(signature)
            guides.append({"id": row["id"], "surface": row["surface"], "method": recipe["technique"],
                           "cue": MOUNTS[recipe["mount"]] + "；" + OWNERSHIP[recipe["ownership"]],
                           "technique": TECHNIQUES[recipe["technique"]]})
            db.execute("""INSERT OR IGNORE INTO survey_camera_lesson_uses(lesson,run,house,stage,batch,created)
                          VALUES(?,?,?,?,?,?)""", (row["id"], run, house, stage, batch[0] if batch else "", time()))
            if len(guides) == 3:
                break
        return guides


def _describe(pose):
    return {k: pose.get(k) for k in ("viewAngle", "fov", "pitch", "heading")}


def _compare(success, earlier):
    if not earlier:
        return None
    if success.get("pano") != earlier.get("pano"):
        return "换了街景机位"
    if (success.get("fov") or 0) < (earlier.get("fov") or 0) - 5:
        return "在同一机位缩小视野，放大局部"
    if (success.get("fov") or 0) > (earlier.get("fov") or 0) + 5:
        return "在同一机位拉宽视野"
    return "在同一机位对照画面"


def snapshots(db, run):
    rows = db.execute("""SELECT l.*,(SELECT count(*) FROM survey_camera_lesson_uses u WHERE u.lesson=l.id) uses
        FROM survey_camera_reflections l WHERE l.run=? AND l.status<>'withdrawn'""", (run,))
    results = {}
    for row in rows:
        item = {"cameraReflectionStatus": row["status"], "cameraReflection": None}
        if row["status"] == "ready":
            recipe = _json(row["recipe"])
            item["cameraReflection"] = {"id": row["id"], "cue": MOUNTS[recipe["mount"]] + "；" + OWNERSHIP[recipe["ownership"]],
                "technique": TECHNIQUES[recipe["technique"]], "method": recipe["technique"], "surface": row["surface"],
                "evidenceAttempt": row["seq"], "evidenceDigest": row["digest"], "cropDigest": row["crop_digest"],
                "contrastAttempt": row["contrast_seq"], "contrastDigest": row["contrast_digest"],
                "obstruction": OBSTRUCTIONS[recipe["obstruction"]], "viewChange": recipe.get("viewChange"),
                "model": row["model"], "usageCount": row["uses"]}
        results[row["house"]] = item
    for row in db.execute("""SELECT u.house,u.stage,u.batch,u.outcome,u.reason,l.id,l.house source_house,
            l.run source_run,l.seq,l.status,l.recipe,h.seq source_order FROM survey_camera_lesson_uses u
            JOIN survey_camera_reflections l ON l.id=u.lesson JOIN survey_houses h ON h.run=l.run AND h.id=l.house
            WHERE u.run=? ORDER BY u.created,l.id""", (run,)):
        recipe = _json(row["recipe"])
        use = {"id": row["id"], "stage": row["stage"], "batchId": row["batch"] or None, "outcome": row["outcome"],
               "reason": row["reason"], "sourceRun": row["source_run"], "sourceHouse": row["source_house"],
               "sourceOrder": row["source_order"], "evidenceAttempt": row["seq"], "active": row["status"] == "ready",
               "technique": TECHNIQUES.get(recipe.get("technique"))}
        item = results.setdefault(row["house"], {"cameraReflection": None, "cameraReflectionStatus": None})
        item.setdefault("cameraLessonUses", []).append(use)
    return results


def reflect_one(store, providers, *, run=None):
    now, owner = time(), uuid4().hex
    with store.write() as db:
        job = db.execute("""SELECT l.* FROM survey_camera_reflections l JOIN survey_runs r ON r.id=l.run
            WHERE l.status IN ('pending','retry','running') AND l.next_try<=? AND (? IS NULL OR l.run=?)
            ORDER BY (r.state='running') DESC, r.updated DESC,l.updated DESC,l.id DESC LIMIT 1""", (now, run, run)).fetchone()
        if not job:
            return False
        db.execute("UPDATE survey_camera_reflections SET status='running',owner=?,next_try=? WHERE id=?",
                   (owner, now + 180, job["id"]))
        key = (job["run"], job["house"])
        current = db.execute("SELECT * FROM survey_shots WHERE run=? AND house=? AND seq=?", (*key, job["seq"])).fetchone()
        # Later failed shots can also be earlier *unsuccessful inspections* of an archive;
        # prefer an actual previous capture with an explicitly recorded failure.
        earlier = db.execute("""SELECT * FROM survey_shots WHERE run=? AND house=? AND seq<>?
            AND outline_version=? AND filename IS NOT NULL AND digest<>? AND reading IS NOT NULL
            AND json_extract(reading,'$.reason') IN ('unreadable','occluded','not_visible','wrong_house','ambiguous','no_verified_plate')
            ORDER BY (seq<?) DESC, abs(seq-?),seq LIMIT 1""", (*key, job["seq"], job["version"], job["digest"],
                                                                  job["seq"], job["seq"])).fetchone()
    try:
        original = store.photo(job["run"], current["filename"], digest=job["digest"])
        zoom = _json(current["reading"]).get("zoom") or {}
        crop = store.zoom_photo(job["run"], zoom["filename"])
        if not original or not crop or sha256(crop).hexdigest() != job["crop_digest"]:
            raise ValueError("missing_verified_images")
        prior = store.photo(job["run"], earlier["filename"], digest=earlier["digest"]) if earlier else None
        if not prior:
            earlier = None
        success_pose = _json(current["pose"])
        prior_pose = _json(earlier["pose"]) if earlier else None
        detail = zoom.get("detail") or {}
        if detail.get("sha256") and detail.get("pose"):
            native = store.frontage_photo(job["run"], detail["sha256"])
            if not native:
                raise ValueError("missing_native_detail")
            prior, prior_pose, earlier = original, success_pose, current
            original, success_pose = native, detail["pose"]
        prompt = ("Debrief this completed Street View search using only the photographs. First is the successful full frame, "
                  "then its independently re-read plaque crop, then optionally a frame in which the search failed. "
                  f"The verified surface is {job['surface']}; the full frame used {_describe(success_pose)}. "
                  "Identify where the plaque was attached, what ties that fixture to its private entrance, and a camera "
                  "technique that another inspector can apply to a different house. Do not transcribe any text. "
                  "Set usable false if the photographs do not support a transferable technique or physical ownership. "
                  "Use unknown for an unobserved obstruction. Do not infer improvements that are not pictured.")
        if prior_pose:
            prompt += f" The comparison photo used {_describe(prior_pose)}. Compare the reason it missed the sign."

        def count(kind):
            with store.write() as db:
                row = db.execute("SELECT owner FROM survey_camera_reflections WHERE id=?", (job["id"],)).fetchone()
                if not row or row[0] != owner:
                    raise ValueError("withdrawn")
                db.execute("""INSERT INTO survey_requests VALUES(?,?,1) ON CONFLICT(run,kind)
                              DO UPDATE SET count=count+1""", (job["run"], kind))

        provider = providers("google")(count)
        result = provider.reflect_capture(VISUAL_SCHEMA, prompt, original, crop, prior)
        if (type(result.get("usable")) is not bool or result.get("mount") not in MOUNTS or
                result.get("ownership") not in OWNERSHIP or result.get("technique") not in TECHNIQUES or
                result.get("obstruction") not in OBSTRUCTIONS):
            raise ValueError("invalid_reflection")
        recipe = {k: result[k] for k in ("mount", "ownership", "technique", "obstruction")}
        recipe["viewChange"] = _compare(success_pose, prior_pose)
        usable = result["usable"] and recipe["mount"] != "unclear" and recipe["ownership"] != "unclear"
        with store.write() as db:
            db.execute("""UPDATE survey_camera_reflections SET status=?,recipe=?,model=?,contrast_seq=?,contrast_digest=?,
                owner=NULL,report_dirty=1,updated=? WHERE id=? AND owner=?""", ("ready" if usable else "insufficient",
                json.dumps(recipe) if usable else None, provider.vision_model, earlier["seq"] if earlier else None,
                earlier["digest"] if earlier else None, time(), job["id"], owner))
    except Exception:
        logging.getLogger(__name__).exception("Camera reflection could not finish for %s", job["id"])
        failures = job["failures"] + 1
        with store.write() as db:
            db.execute("""UPDATE survey_camera_reflections SET status='retry',failures=?,next_try=?,owner=NULL
                          WHERE id=? AND owner=?""", (failures, time() + min(3600, 10 * 2 ** min(failures, 8)),
                                                     job["id"], owner))
    return True


def reflection_worker(store, providers, enabled, write_report):
    wait = Event()
    while True:
        try:
            with store.write() as db:
                dirty = db.execute("""SELECT l.id,l.run,l.updated FROM survey_camera_reflections l JOIN survey_runs r
                    ON r.id=l.run WHERE l.report_dirty=1 AND r.state='completed' LIMIT 1""").fetchone()
            if dirty:
                write_report(dirty["run"])
                with store.write() as db:
                    db.execute("UPDATE survey_camera_reflections SET report_dirty=0 WHERE id=? AND updated=?",
                               (dirty["id"], dirty["updated"]))
        except Exception:
            logging.getLogger(__name__).exception("Camera reflection report update unavailable")
        try:
            if enabled() and reflect_one(store, providers):
                continue
        except Exception:
            logging.getLogger(__name__).exception("Camera reflection queue unavailable")
        wait.wait(5)
