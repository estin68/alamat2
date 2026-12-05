"""Reports shared by typed addresses, drawn selections and the survey panel."""
from pathlib import Path
from hashlib import sha256
from shapely.geometry import Point, mapping, shape

from alamat_codes import ClaimConflict
from entrance_review import EntranceEvidenceError
from map_address_registry import list_map_addresses, save_map_entrance
from street_survey import estimate_missing, in_segment, projected, road_position, route_cells, survey_conflict


def registered_row(rec):
    return {"number": rec["houseNumber"], "literal": (rec.get("surveyProof") or {}).get("literal", rec["houseNumber"]),
            "status": "reused", "point": rec["entrance"], "addressId": rec["id"],
            **{k: rec[k] for k in ("viewpoint", "footprint", "surveyProof") if k in rec}}


def records_for(path, route, spec):
    if spec.get("cold"):
        return []
    polygon = shape(spec["polygon"]) if spec.get("polygon") else route.boundary
    rows = []
    for rec in list_map_addresses({},path)["records"]:
        xy = rec["entrance"]
        p = projected(xy,route.project)
        if rec.get("surveyStreet",rec["street"]) != route.street or not polygon.covers(Point(xy["lng"],xy["lat"])) or not in_segment(route.road,p,spec.get("span")):
            continue
        rows.append({**registered_row(rec), "side": road_position(route.road,p)[2]})
    return rows


def is_registered_photo_pin(row):
    return (row.get("status") in ("reused", "verified")
            and ((row.get("surveyProof") or {}).get("method") in ("operator_photo_feedback", "google_independent_views")
                 or bool(row.get("addressId") and row.get("evidence"))))


def refresh_reviewed_pins(report, active, frame_current=None):
    """Refresh archived entrance locations and discard interpolations that depended on a retired pin."""
    current = {row["addressId"]: row for row in active}
    rows, withdrawn = [], set()
    changed = False
    old_doors = report["doors"]
    for old in old_doors:
        if not is_registered_photo_pin(old):
            rows.append(old)
            continue
        live = current.get(old.get("addressId"))
        if live is not None:
            moved = (live["point"] != old.get("point") or live["number"] != old["number"]
                     or "side" in live and "side" in old and live["side"] != old["side"])
            if moved:
                withdrawn.add(old["number"])
            proof = live.get("surveyProof") or {}
            replaced = (old.get("surveyProof") and old["surveyProof"] != proof
                        or old.get("evidence") and old["evidence"] != proof.get("evidence"))
            if moved or replaced:
                # The earlier camera frames describe the old attribution; they remain in the original photo archive.
                merged = dict(live)
            else:
                merged = {k: v for k, v in old.items() if k not in ("viewpoint", "footprint", "surveyProof")}
                merged.update(live)
                merged["status"] = old["status"]
            rows.append(merged)
            changed |= merged != old
            continue
        changed = True
        withdrawn.add(old["number"])
        literal = old.get("observedLiteral") or (old.get("literal") if old.get("evidence") else None)
        if literal:
            # Keep an independent read from the archived survey at its original level of certainty.
            frames = [old["reading"]] if old.get("reading") else []
            frames.extend(g["plate"] for g in old.get("evidence", []) if isinstance(g, dict)
                          and g.get("literal", literal) == literal and g.get("plate"))
            reading = next((f for f in frames if frame_current is None or frame_current(f)), None)
            if frames and reading is None:
                continue
            observed = {k: old[k] for k in ("number", "rawLiteral") if k in old}
            observed.update(status="read", reason=old.get("surveyReason") or "needs_views", literal=literal)
            if reading:
                observed["reading"] = reading
                if reading.get("pose"):
                    observed["viewpoint"] = reading["pose"]
            rows.append(observed)
    if changed:
        rows = [row for row in rows if row["status"] != "inferred" or withdrawn.isdisjoint(row.get("neighbors", ()))]
        report["doors"] = rows
        counts = report["counts"]
        if "identifiedFrontages" in counts:
            counts["identifiedFrontages"] -= sum(bool(r.get("point")) for r in old_doors) - sum(bool(r.get("point")) for r in rows)
        if "pending" in counts:
            counts["pending"] += sum(r["status"] == "read" for r in rows) - sum(r["status"] == "read" for r in old_doors)
        for key, status in (("inferred", "inferred"), ("reused", "reused"), ("newVerified", "verified")):
            if key in counts:
                counts[key] = sum(r["status"] == status for r in rows)
    return changed


def store_pairs(path, job, route, rows, cold, *, footprints=None):
    for row in rows:
        if row["status"] != "paired":
            continue
        if route.street.startswith("osm:"):
            row.update(status="read", reason="unnamed_street")
            continue
        if cold:
            row["status"] = "verified"
            continue
        proof = {k:row[k] for k in ("literal","evidence","outlineStatus","appearance") if row.get(k)}
        proof.update(jobId=job, method="google_independent_views")
        payload = {"street":route.street,"houseNumber":row["number"],"entrance":row["point"],"viewpoint":row["viewpoint"]}
        if footprints is not None:
            if row.get("candidateId") in footprints:
                payload["footprint"] = footprints[row["candidateId"]]
                proof.update(candidateId=row["candidateId"])
        elif row["outlineStatus"]=="supported" and route.outlines:
            pin = Point(row["point"]["lng"], row["point"]["lat"])
            candidates = sorted((r for r in route.outlines if r.distance(pin)*111320 <= 7),key=pin.distance)
            if candidates and (len(candidates)==1 or (candidates[1].distance(pin)-candidates[0].distance(pin))*111320>=1):
                payload["footprint"] = mapping(candidates[0])
        try:
            saved = save_map_entrance(payload,path,boundary=route.boundary,survey_proof=proof)
        except (ClaimConflict, EntranceEvidenceError):
            row.update(status="conflict",reason="registry_conflict")
            continue
        if saved["status"] != "saved":
            row.update(status="read",reason=saved["status"])
            continue
        row.update(status="verified" if saved["surveyNew"] else "reused",addressId=saved["addressId"],point=saved["entrance"])
        if saved.get("viewpoint"):
            row["viewpoint"] = saved["viewpoint"]


def measured_gates(groups, project):
    gates = []
    for group in groups:
        for xy in group:
            point = projected(xy, project)
            if all(point.distance(other) > 2 for other in gates):
                gates.append(point)
    return gates


def frontage_counts(doors, gates, project):
    located = [projected(door["point"], project) for door in doors if door.get("point") and door["status"] != "conflict"]
    unnumbered = sum(all(gate.distance(point) > 2 for point in located) for gate in gates)
    return {"identifiedFrontages": len(located) + unnumbered,
            "pending": unnumbered + sum(door["status"] in ("read", "paired", "conflict") for door in doors)}


def make_report(store, job, route, spec, parts, *, persist=False):
    path = Path(store.namespace)
    by_number = {}
    obs = set()
    doors_by_number = {}
    gates = measured_gates((part["gates"] for part in parts), route.project)
    covered = []
    sides_seen = {"1":0,"-1":0}
    for i, part in enumerate(parts):
        for row in part["doors"]:
            if not row.get("rawLiteral"):
                obs.add(row["number"])
            doors_by_number.setdefault(row["number"],[]).append(dict(row))
        for side, count in part["sides"].items():
            sides_seen[side] += count
        covered.extend({**c,"id":f"{i+1}.{c['id']}"} for c in part["coverage"])
    for n, items in doors_by_number.items():
        located = [r for r in items if r["status"]=="paired"]
        row = located[0] if located else min(items, key=lambda item: bool(item.get("rawLiteral")))
        if (any(survey_conflict(r) for r in items) or
                any(projected(r["point"],route.project).distance(projected(row["point"],route.project))>2
                    or r["literal"]!=row["literal"] for r in located)):
            row.update(status="conflict",reason="conflict")
        elif not located and row.get("displayPoint") and any(
            other["literal"] != row["literal"] or projected(other["displayPoint"], route.project).distance(
                projected(row["displayPoint"], route.project)) > 6
            for other in items if other.get("displayPoint")
        ):
            row.update(status="conflict", reason="conflict")
        by_number[n] = row
    located = [r for r in by_number.values() if r["status"]=="paired"]
    for i, a in enumerate(located):
        for b in located[i+1:]:
            if projected(a["point"],route.project).distance(projected(b["point"],route.project)) <= 2:
                for row in (a,b):
                    row.update(status="conflict",reason="conflict")
    if persist:
        store_pairs(path,job,route,list(by_number.values()),spec.get("cold",False))
    for row in records_for(path,route,spec):
        n = row["number"]
        if n not in by_number:
            by_number[n] = row
        elif by_number[n]["status"]=="read":
            observed = by_number[n]
            by_number[n] = {**row,"observedLiteral":observed["literal"],"surveyReason":observed.get("reason"),
                            "cameras":observed.get("cameras",0),"reading":observed.get("reading"),
                            **({"rawLiteral": observed["rawLiteral"]} if observed.get("rawLiteral") else {})}
        elif row.get("footprint") and by_number[n]["status"] in ("verified","reused"):
            by_number[n]["footprint"] = row["footprint"]
    doors = list(by_number.values())
    cells = route_cells(route.road,route.junctions,route.coordinate,spec.get("span"))
    anchors = [r for r in doors if r.get("evidence") or r.get("surveyProof") or r.get("observedLiteral")]
    # Keep every read/conflict as a blocker. A bare map point cannot be an interpolation anchor.
    eligible = [r for r in doors if r["status"]!="reused" or r in anchors]
    prior_count = len(eligible)
    estimate_missing(eligible,gates,route.road,route.project,route.coordinate,cells)
    doors.extend(r for r in eligible[prior_count:] if r["number"] not in by_number)
    # Count uncovered sides including sections which have not started yet.
    needed = [c for c in cells if not spec.get("polygon") or
              shape(spec["polygon"]).distance(Point(*route.coordinate(c["center"]).values())) < .00022]
    if not parts:
        covered = [{**{k:v for k,v in c.items() if k not in ("center","start","end")},
                    "sides":{"1":"pending","-1":"pending"}} for c in needed]
    requests, budget = store.stats(job)
    started = store.get(job)
    shots = sum(p["shots"] for p in parts)
    counts = {s:sum(d["status"]==s for d in doors) for s in ("verified","reused","inferred")}
    span = spec.get("span")
    candidates = [roof for roof in route.outlines if in_segment(route.road,projected(roof.representative_point().coords[0],route.project),span)
                  and (not spec.get("polygon") or shape(spec["polygon"]).intersects(roof))]
    signature = sha256("|".join(sorted(d for p in parts for d in p.get("digests",[]))).encode()).hexdigest()
    return {"jobId":job,"sourceEngine":"google_survey","street":route.street,"strategy":spec.get("strategy","landmark"),"inputSignature":signature,
            "cold":spec.get("cold",False),"outlines":len(candidates),"coverage":covered,"starts":{},
            "segment": {"index":span[0],"startMeters":span[1],"endMeters":span[2]} if span else None,
            "state":"inspected" if shots else "no_image","availableFrames":shots,
            "completedFrames":sum(p.get("inspected",p["shots"]) for p in parts),"frames":[],
            "failedFrames":sum(p["visionFailed"] for p in parts),"sources":["Google Street View"],"continuable":False,
            "sidesObserved":sides_seen, "viewsNeedingFollowUp":{"unreadable":sum(p["unreadable"] for p in parts)},
            "doors":sorted(doors,key=lambda d:(len(d["number"]),d["number"])),
            "counts":{**frontage_counts(doors, gates, route.project), "read":len(obs),
                      "formatSuggested":sum(r.get("rawLiteral") is not None for r in doors),
                      "newVerified":counts["verified"],"reused":counts["reused"],"inferred":counts["inferred"],
                      "unknownSides":sum(s!="inspected" for c in covered for s in c["sides"].values())},
            "usage":{"googleStaticRequests":requests.get("static",0),"googlePanoramaRequests":requests.get("metadata",0),
                     "openaiVisionRequests":requests.get("vision",0),"openaiAgentRequests":requests.get("agent",0),
                     "elapsedMs":round((started["updated"]-started["created"])*1000)},"budget":budget}


def restore_conflicts(report):
    """Interpret stored reads and interpolations using the evidence recorded with this report."""
    doors = report.get("doors", [])
    conflicts = [row for row in doors if survey_conflict(row)]
    if not conflicts:
        return False
    disputed = {row["number"] for row in conflicts}
    retained = [row for row in doors if row["status"] != "inferred" or disputed.isdisjoint(row.get("neighbors", ()))]
    corrected = [row for row in conflicts if row["status"] != "conflict"
                 or row.get("surveyReason") == "conflict" and row.get("point")]
    if not corrected and len(retained) == len(doors):
        return False
    # With no segment checkpoints, each revoked interpolation still records an observed, unnumbered gate.
    counts = report["counts"]
    counts["pending"] += len(doors) - len(retained) + sum(row["status"] in ("reused", "verified") for row in corrected)
    if "identifiedFrontages" in counts:
        counts["identifiedFrontages"] -= sum(bool(row.get("point")) for row in corrected)
    for row in corrected:
        row.update(status="conflict", reason="conflict")
        if row.get("surveyReason") == "conflict":
            # The old merge copied the registry location and proof onto a separate observation.
            for key in ("point", "viewpoint", "footprint", "surveyProof", "addressId", "side"):
                row.pop(key, None)
            if row.get("observedLiteral"):
                row["literal"] = row["observedLiteral"]
            if (row.get("reading") or {}).get("pose"):
                row["viewpoint"] = row["reading"]["pose"]
    report["doors"] = retained
    for key, status in (("inferred", "inferred"), ("reused", "reused"), ("newVerified", "verified")):
        if key in counts:
            counts[key] = sum(row["status"] == status for row in retained)
    return True


def as_result(spec, report):
    rows = report["doors"]
    known = [{"number":r["number"],"source":"verified","point":[r["point"]["lng"],r["point"]["lat"]],
              "street":report["street"],"approachStreet":report["street"],
              **{k:r[k] for k in ("addressId","footprint","viewpoint") if r.get(k)},
              **({"surveyJob":r["surveyProof"]["jobId"]} if r.get("surveyProof") else
                 {"surveyJob":report["jobId"]} if r.get("evidence") else {})}
             for r in rows if r["status"] in ("verified","reused") and not report["cold"]]
    result = {"sourceEngine":"google_survey","report":report,"entrances":known,"scanned":report["completedFrames"],
              "usage":report["usage"],"budget":report["budget"],"status":"survey"}
    if spec["kind"]=="address":
        row = next((r for r in rows if r["number"]==spec["number"]),{})
        result.update(status="verified" if row.get("status") in ("verified","reused") else row.get("status","needs_evidence"),
                      houseNumber=spec["number"],observed=row,approachStreet=report["street"])
        if result["status"]=="verified":
            result.update(entrance=row["point"],viewpoint=row.get("viewpoint"))
    elif spec["kind"]=="selection":
        result["status"] = "coverage" if known else "needs_evidence"
    return result
