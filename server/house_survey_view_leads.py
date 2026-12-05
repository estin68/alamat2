"""Reuse image-localized leads without treating multiple zooms of one sign as different subjects."""

from math import hypot
from base64 import b64encode

from house_survey_geometry import image_box
from street_view_geometry import SIZE, angular_gap, image_ray


def view_region(shot, box):
    left, top, right, bottom = box
    x, y = (left + right) * SIZE / 2000, (top + bottom) * SIZE / 2000
    heading, pitch = image_ray(shot.pose, x, y)
    left_ray = image_ray(shot.pose, left * SIZE / 1000, y)[0]
    right_ray = image_ray(shot.pose, right * SIZE / 1000, y)[0]
    diameter = angular_gap(left_ray, right_ray)
    return shot.pose["pano"], heading, pitch, diameter


def same_subject(first, second):
    if first[0] != second[0]:
        return False
    # Match small detection jitter. Do not merge opposite posts or nearby signs at the same property.
    radius = min(1.3, max(.45, .55 * min(first[3], second[3])))
    return hypot(angular_gap(first[1], second[1]), first[2] - second[2]) <= radius


def registered_region(a, ray_a, b, ray_b, by_seq, load_raw, originals):
    if (not load_raw or ray_a[0] != ray_b[0] or a["attempt"] == b["attempt"] or
            hypot(angular_gap(ray_a[1], ray_b[1]), ray_a[2] - ray_b[2]) > 7):
        return False
    from street_entrance import match_street_plate
    frames = []
    for item in (a, b):
        seq = item["attempt"]
        if seq not in originals:
            originals[seq] = b64encode(load_raw(by_seq[seq]))
        frames.append({"image": originals[seq], "box": [n / 1000 for n in item["region"]]})
    try:
        return match_street_plate({"frames": frames})["status"] == "matched"
    except ValueError:
        return False


def grouped_candidates(entries, by_seq, load_raw=None):
    ranked = []
    for item in entries:
        shot = by_seq.get(item.get("attempt"))
        box = image_box(item.get("region") or item.get("box"))
        if not shot or not box or item.get("sourceDigest", shot.row["digest"]) != shot.row["digest"]:
            continue
        normalized = {**item, "attempt": shot.seq, "region": box, "sourceDigest": shot.row["digest"]}
        area = (box[2] - box[0]) * (box[3] - box[1])
        pixels = area * (4 if shot.search.get("captureSource") == "native" else 1)
        ranked.append((pixels, normalized, view_region(shot, box)))
    kept = []
    originals = {}
    for _, item, region in sorted(ranked, key=lambda record: -record[0]):
        if not any(same_subject(region, previous) or registered_region(item, region, old, previous, by_seq, load_raw, originals) for previous, old in kept):
            kept.append((region, item))
    return [item for _, item in kept]


def inherit_sources(state, shots, load_raw=None):
    prior = state.pop("priorStage", None)
    if not isinstance(prior, dict):
        return
    by_seq = {s.seq: s for s in shots}
    digests = prior.get("visitedSources", {})
    checked = {s.seq for s in shots if digests.get(str(s.seq)) == s.row["digest"]}
    ref = prior.get("reference") or {}
    if ref.get("attempt") in checked and image_box(ref.get("box")):
        state.update(reference=ref, referenceCount=len(checked))
    for pano, local in (prior.get("localReferences") or {}).items():
        seq = local.get("shot", {}).get("seq")
        if seq in checked and by_seq[seq].row["digest"] == local.get("sourceDigest"):
            state.setdefault("localReferences", {})[pano] = local
    state["visited"] = [i for i in prior.get("visited", []) if i in checked]
    leads = [l for l in prior.get("leads", []) if l["attempt"] in checked and image_box(l.get("region"))]
    rejected = [r for r in prior.get("rejectedCandidates", []) if r.get("attempt") in checked and
                by_seq[r["attempt"]].row["digest"] == r.get("sourceDigest") and image_box(r.get("box"))]
    discarded = [(r["attempt"], view_region(by_seq[r["attempt"]], r["box"])) for r in rejected
                 if r.get("reason") in ("not_fixed", "ownership_not_verified")]
    plausible = [l for l in leads if l.get("possiblePlaque")]
    plausible.extend({**r, "region": r["box"]} for r in rejected
                     if r.get("reason") in ("unreadable", "unknown_surface", "outside_frontage", "unlocalized_gate"))
    state["archivedCrops"] = [l for l in grouped_candidates(plausible, by_seq, load_raw)
                              if not any(same_subject(view_region(by_seq[l["attempt"]], l["region"]), ray)
                                         for _, ray in discarded)]
    state["leads"] = [*leads]
    state["visited"] = sorted(checked.intersection(state["visited"]))
    if prior.get("bestAttempt") in checked:
        state["bestAttempt"] = prior["bestAttempt"]
    state["reason"] = prior.get("reason") or "no_verified_plate"
    # This harvest predates the expanded oblique-camera search. Use previous sites as seeds only.
    if prior.get("stations"):
        state["stations"] = prior["stations"]
