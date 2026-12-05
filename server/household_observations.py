"""Import documented field observations and read saved household records without taking new photos."""
from contextlib import closing
from datetime import date
import json
from pathlib import Path
import re

from shapely.geometry import shape

from survey_ledger import encode


def import_observations(store, study):
    from google_survey_jobs import captured_photos, road_for
    from survey_households import in_selection, street_layout

    report = study["report"]
    if not re.fullmatch(r"/areas/[a-zA-Z0-9_-]+\.html", report):
        raise ValueError("Invalid study path")
    observed_on = date.fromisoformat(study["observedOn"]).isoformat()
    jobs = {}
    rows = []
    for note in study["observations"]:
        job, slot = note["jobId"], note["slotId"]
        if job not in jobs:
            spec = json.loads(store.get(job)["spec"])
            if spec.get("kind") != "selection" or not spec.get("polygon"):
                raise ValueError("Observation needs a saved selection")
            street = spec["street"]
            slots, *_ = street_layout(road_for(street), Path(store.namespace))
            area = shape(spec["polygon"])
            _, frames = captured_photos(store, job, records=[])
            jobs[job] = street, {s["slotId"]: s["candidateId"] for s in slots if s["countBasis"] and in_selection(s, area)}, frames
        street, members, frames = jobs[job]
        if slot not in members or not re.fullmatch(r"[A-Za-z0-9_-]+", note["anchor"]):
            raise ValueError("Observation does not match a counted household in this selection")
        photos = []
        for photo in note["photos"]:
            frame = frames.get(photo["id"])
            if not frame or not frame.get("digest") or not photo["label"].strip():
                raise ValueError("Observation requires an existing photograph from this job")
            if (frame.get("slotId") and frame["slotId"] != slot
                    or frame.get("candidateId") and frame["candidateId"] != members[slot]):
                raise ValueError("Photograph was targeted at another household")
            photos.append({"id": photo["id"], "label": photo["label"], "digest": frame["digest"]})
        if not photos or not note["label"].strip() or not note["text"].strip():
            raise ValueError("Observation, summary and photo evidence are required")
        rows.append((store.namespace, street, slot, job, report + "#" + note["anchor"], observed_on,
                     note["label"], note["text"], encode(photos)))
    added = 0
    with store.write() as db:
        for row in rows:
            cur = db.execute("""INSERT INTO survey_household_observations
                (namespace,street,slot,job,source,observed_on,label,observation,photos)
                VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(namespace,street,slot,job,source) DO NOTHING""", row)
            if cur.rowcount:
                added += 1
            else:
                existing = db.execute("""SELECT observed_on,label,observation,photos FROM survey_household_observations
                    WHERE namespace=? AND street=? AND slot=? AND job=? AND source=?""", row[:5]).fetchone()
                if tuple(existing) != row[5:]:
                    raise ValueError("A different observation already exists at this source")
    return added


def saved_household_record(store, slot_id):
    if not isinstance(slot_id, str) or not re.fullmatch(r"[a-f0-9]{20}", slot_id):
        raise ValueError("Invalid household ID")
    with closing(store.connect()) as db:
        row = db.execute("""SELECT r.street,r.revision,h.value AS household,
                (SELECT MAX(v.revision) FROM survey_household_revisions v
                 WHERE v.namespace=r.namespace AND v.street=r.street) AS latest
            FROM survey_household_revisions r, json_each(r.data,'$.households') h
            WHERE r.namespace=? AND json_extract(h.value,'$.slotId')=? ORDER BY r.revision DESC LIMIT 1""",
                         (store.namespace, slot_id)).fetchone()
    if not row:
        return {"status": "unavailable"}
    from google_survey_jobs import selection_street_label
    return {"status": "available", "household": json.loads(row["household"]), "street": row["street"],
            "streetLabel": selection_street_label(row["street"]), "revision": row["revision"],
            "archived": row["revision"] != row["latest"]}


if __name__ == "__main__":
    from argparse import ArgumentParser
    from google_survey_jobs import ledger, road_for
    from survey_households import household_report

    parser = ArgumentParser(description=__doc__)
    parser.add_argument("study", type=Path)
    study = json.loads(parser.parse_args().study.read_text())
    store = ledger()
    added = import_observations(store, study)
    streets = {json.loads(store.get(note["jobId"])["spec"])["street"] for note in study["observations"]}
    for street in sorted(streets):
        household_report(store, road_for(street))
    print(f"Saved {added} new observations. Refreshed {len(streets)} street inventories.")
