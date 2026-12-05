"""Reviewed links between unassigned archive readings and stable household slots."""

from functools import cache
from math import isfinite
from pathlib import Path

from shapely.geometry import shape

from google_survey_jobs import captured_photo_id, checkpoint_photos
from house_survey_geometry import position
from house_survey_google import plate_literal
from house_survey_store import parsed


@cache
def candidate_sources():
    path = Path(__file__).with_name("data") / "temiang-replay-candidates.json"
    return parsed(path.read_text(encoding="utf-8"))


def archived_candidate(db, namespace, record, evidence, has_feedback):
    job_id, photo_id = evidence["jobId"], evidence["photoId"]
    job = db.execute("SELECT spec FROM jobs WHERE namespace=? AND id=?", (namespace, job_id)).fetchone()
    if job is None:
        return None
    spec = parsed(job[0])
    if spec.get("kind") != "selection" or spec.get("street") != record["street"]:
        return None
    if has_feedback:
        review = db.execute("""SELECT action,literal FROM survey_photo_feedback
                               WHERE job=? AND photo=? ORDER BY revision DESC LIMIT 1""", (job_id, photo_id)).fetchone()
        if review and (review[0] in ("missed", "unreadable", "streetview_missing")
                       or review[0] == "correct" and plate_literal(review[1]) != evidence["literal"]):
            return None
    for key, shot in checkpoint_photos(db, job_id):
        reading = shot.get("read") or {}
        digest = reading.get("digest")
        if not isinstance(digest, str) or not digest or captured_photo_id(job_id, key, digest) != photo_id:
            continue
        pose = shot.get("pose")
        if (not isinstance(pose, dict) or not isinstance(pose.get("pano"), str) or not pose["pano"]
                or not all(type(pose.get(k)) in (int, float) and isfinite(pose[k]) for k in ("heading", "pitch", "fov"))):
            return None
        footprint = shape(record["geometry"])
        for mark in reading.get("marks", []):
            literal = plate_literal(mark.get("literal"))
            if (not literal or literal != evidence["literal"] or mark.get("box") != evidence["box"]
                    or mark.get("reader") != "openai"):
                continue
            try:
                position(pose.get("point"))
                if footprint.covers(position(mark.get("displayPoint"))):
                    return {"literal": literal, "pose": pose}
            except ValueError:
                continue
    return None


def recovered_replay_candidates(db, namespace, records):
    sources = candidate_sources()
    relevant = [(house_id, record, sources.get(record.get("slotId"))) for house_id, record in records.items()]
    relevant = [(house_id, record, evidence) for house_id, record, evidence in relevant
                if evidence and evidence["street"] == record.get("street")]
    if not relevant or db is None:
        return {}
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"jobs", "segments"}.issubset(tables):
        return {}
    return {house_id: candidate for house_id, record, evidence in relevant
            if (candidate := archived_candidate(db, namespace, record, evidence, "survey_photo_feedback" in tables))}
