"""Standalone HTML evidence from committed survey records and their original photos."""

import json
from datetime import datetime, timezone
from html import escape
from io import BytesIO
from urllib.parse import urlencode
from pathlib import PurePosixPath

from PIL import Image, ImageDraw, ImageFont
from shapely import get_parts
from shapely.geometry import LineString, box, shape

from house_survey_copy import english_archive
from house_survey_geometry import SurveyGeometry, image_box
from house_survey_store import atomic_bytes


REASONS = {
    "confirmed": "House number verified", "wrong_house": "The number or view may belong to a neighboring home", "ambiguous": "The number or its entrance is uncertain",
    "hint_mismatch": "The independent reading differs from the clue",
    "duplicate_number": "A neighboring home has the same number. Check which entrance it belongs to.",
    "conflicting_reads": "The photos produced conflicting readings",
    "independent_view_unavailable": "Only one archived view shows a clear number. Check its original photo and close-up to verify the entrance.",
    "no_verified_plate": "Street gates were distinguished. The house number still needs verification.",
    "partial_plate": "The number belongs to this home, but some characters are unreadable",
    "unreadable": "Number visible but unreadable", "occluded": "Entrance or number obstructed", "not_visible": "No number visible in this view",
    "possible_no_plate": "No number was seen on the front door or gate", "incomplete_views": "The views of the front door or gate were insufficient to check the number",
    "no_coverage": "No Street View coverage in front of this home", "no_station": "No viewpoint aligned with this home", "no_image": "No photo returned for this viewpoint",
    "uncertain_outline": "Home outline or frontage needs review", "unresolved_row": "Row boundaries need review", "satellite_gap": "Gap in satellite imagery",
    "correct": "Manually verified", "corrected": "Manually corrected", "rejected": "Marked as the wrong home",
    "located": "Entrance corrected manually", "first_pass": "First facade photo", "off_front_road": "Viewpoint is off this home's frontage street",
    "too_far": "Viewpoint is too far away", "outside_frontage": "Viewpoint is outside the width of this home",
    "blocked_sightline": "The camera points away from the frontage or across another home", "facade_out_of_frame": "The front door is outside the first photo",
    "missing_facade": "The front door location could not be determined", "angle_too_oblique": "Camera angle is too oblique", "gate_out_of_frame": "The street gate is outside the frame",
}
ROLES = {"exterior": "First facade photo", "door": "Front door", "gate": "Follow-up · Full gate",
         "detail": "Follow-up · Number close-up", "alternate": "Follow-up · Gate from another angle"}
VERIFY_STATUSES = {"matched": "Matched in Street View", "corrected": "Corrected from Street View", "unverified": "Unverified",
                   "conflict": "Conflicting readings need review", "pending": "Awaiting verification", "running": "Verifying"}
STYLE = """
:root{color-scheme:light;--ink:#24322f;--muted:#56645f;--line:#e0e7df;--paper:#f3f5ef;--accent:#135a46}
*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);font:16px/1.55 Inter,system-ui,sans-serif}
main{max-width:1100px;margin:0 auto;padding:clamp(18px,4vw,52px)}header{margin-bottom:25px;padding-bottom:20px;border-bottom:1px solid var(--line)}
h1,h2,p{margin:0 0 .6em}h1{font-size:clamp(26px,4vw,42px);line-height:1.2}h2{font-size:20px}
a{color:var(--accent);font-weight:650}small,summary,.meta{color:var(--muted)}.metrics,.shots{display:grid;gap:14px;grid-template-columns:repeat(auto-fit,minmax(min(100%,245px),1fr))}
.metric,article,section.card{background:white;border:1px solid var(--line);border-radius:14px;padding:16px;margin-bottom:14px}
.metric strong{display:block;font-size:25px}table{border-collapse:collapse;width:100%}th,td{text-align:left;border-bottom:1px solid var(--line);padding:11px 8px;vertical-align:top}
.scroll{overflow:auto}figure{margin:0}.frame{position:relative}.frame img{display:block;width:100%;height:auto;background:#dae1dd;border-radius:8px}
.mark{position:absolute;border:2px solid #f8ba62;outline:1px solid #603d09;pointer-events:none}.opening{border-color:#6ce6bc;outline:1px solid #135a46}
figcaption{margin-top:10px;color:var(--muted)}pre{overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere}details{margin-top:12px}ol{padding-left:22px}.notice{color:#735428}
.plan{display:block;width:100%;max-height:355px;object-fit:contain;background:#eef2e9;border-radius:8px}
.verified-plates{display:grid;gap:16px;grid-template-columns:repeat(auto-fit,minmax(min(225px,100%),1fr))}
.verified-plates figure{padding:8px;border:1px solid var(--line);border-radius:8px}
.verified-plates .photos{display:grid;grid-template-columns:3fr 2fr;gap:6px}
.verified-plates img{display:block;width:100%;height:120px;object-fit:contain;background:var(--paper)}
"""


def text(value):
    return escape(str(value), quote=True) if value is not None else ""


def shown(value):
    return REASONS.get(value, value or "Pending")


def verification_reason(check):
    note = check.get("observation")
    reason = shown(check.get("reason"))
    if note and check.get("reason") == "unreadable":
        return f"{reason.rstrip('. ')}. {note}"
    return note or reason


def moment(value):
    if value is None:
        return ""
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds")


def location(value):
    if not value:
        return "Location pending"
    return f"{value['lat']:.7f}, {value['lng']:.7f}"


def page(title, body):
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{text(title)} · Alamat</title><style>{STYLE}</style></head><body><main>{body}</main></body></html>"""


def headline(run, title, back=""):
    source = "Google Maps / Street View" if run["source"] == "google" else "Simulated neighborhood · Synthetic imagery"
    return (f"<header>{back}<p class='meta'>Alamat · {source}</p><h1>{title}</h1>"
            f"<small>{text(run['id'])} · {moment(run['createdAt'])}</small></header>")


def latest(house):
    return house["reviews"][-1] if house["reviews"] else None


def arrival(house):
    return house["effective"]["primary"]


def plan_image(run):
    area = shape(run["selection"])
    geo = SurveyGeometry(area)
    bounds = geo.local(area).envelope.buffer(8)
    for house in run["houses"]:
        display = house.get("mapGeometry", house["geometry"])
        if display:
            bounds = bounds.union(geo.local(shape(display)).envelope.buffer(8))
    west, south, east, north = bounds.bounds
    width, height = 920, 420
    scale = min((width - 40) / (east - west), (height - 32) / (north - south))

    def pixel(x, y):
        return width / 2 + (x - (west + east) / 2) * scale, height / 2 - (y - (north + south) / 2) * scale

    with Image.new("RGB", (width, height), "#eef2e9") as image:
        draw = ImageDraw.Draw(image)
        clipping = box(west, south, east, north)
        for house in run["houses"]:
            clipped = geo.local(LineString(house["road"])).intersection(clipping)
            for segment in get_parts(clipped):
                if segment.geom_type == "LineString" and not segment.is_empty:
                    draw.line([pixel(*p) for p in segment.coords], fill="#c7d0c7", width=8)
        draw.polygon([pixel(*p) for p in geo.local(area).exterior.coords], outline="#386c56", width=2)
        for gap in run["gaps"]:
            for part in get_parts(geo.polygon(gap).intersection(clipping)):
                if part.geom_type == "Polygon" and not part.is_empty:
                    draw.polygon([pixel(*p) for p in part.exterior.coords], fill="#ece1c2", outline="#a38c56")
        font = ImageFont.load_default(size=13)
        for house in run["houses"]:
            display = house.get("mapGeometry", house["geometry"])
            if display:
                draw.polygon([pixel(*p) for p in geo.local(shape(display)).exterior.coords], fill="#c9dfce", outline="#4d8269", width=2)
            anchor = geo.local_point(house["anchor"])
            x, y = pixel(anchor.x, anchor.y)
            draw.ellipse((x - 11, y - 11, x + 11, y + 11), fill="#f9fbf7", outline="#22604a", width=2)
            draw.text((x, y), str(house["order"]), fill="#174b38", font=font, anchor="mm")
            if where := arrival(house):
                gate = geo.local_point(where)
                x, y = pixel(gate.x, gate.y)
                draw.ellipse((x - 4, y - 4, x + 4, y + 4), fill="#21634b", outline="#f8fbf7", width=1)
        buffer = BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()


def shown_plate(result):
    prefix = result.get("visiblePrefix")
    return result.get("plate") or (prefix + "…" if prefix else None)


def overview(run):
    rows = []
    for house in run["houses"]:
        review = latest(house)
        result = house["effective"]
        prediction = (house["result"] or {}).get("prediction")
        value = shown_plate(result) or (f"Estimated {prediction['plate']}" if prediction else "—")
        status = shown(result["reason"])
        verification = house.get("predictionVerification")
        if verification and not result.get("visiblePrefix"):
            status = VERIFY_STATUSES.get(verification["status"], status)
            if verification["status"] == "conflict" and verification.get("evidence"):
                literals = dict.fromkeys(item["literal"] for item in verification["evidence"])
                status += " · Photo readings " + ", ".join(literals)
            if verification["status"] == "unverified" and verification.get("reason"):
                status += " · " + verification_reason(verification)
        if review:
            status += " · Reviewed"
        entrance = arrival(house)
        rows.append(f"<tr><td><a href='houses/{house['id']}.html'>Home {house['order']}</a></td>"
                    f"<td>{text(value)}</td><td>{text(status)}</td><td>{location(entrance)}</td>"
                    f"<td>{sum(bool(shot['filename']) for shot in house['shots'])}</td></tr>")
    if not rows:
        rows.append("<tr><td colspan='5'>No individual home outlines could be photographed in this area.</td></tr>")
    gaps = "".join(f"<li>{text(shown(gap['issue']))} · {text(gap.get('anchor') or '')}</li>" for gap in run["gaps"])
    gap_section = f"<section class='card'><h2>Segments to review</h2><ul>{gaps}</ul></section>" if gaps else ""
    progress = run["progress"]
    confirmed = sum(house["effective"]["plateStatus"] == "confirmed" for house in run["houses"])
    predicted = sum(bool((house["result"] or {}).get("prediction")) and not shown_plate(house["effective"])
                    for house in run["houses"])
    partial = sum(bool(house["effective"].get("visiblePrefix")) for house in run["houses"])
    metrics = [("Target homes", progress["total"]), ("First photos processed", progress["captured"]), ("Number checks processed", progress["read"]),
               ("Verified numbers", confirmed), ("Estimated numbers", predicted)]
    if partial:
        metrics.append(("Partial numbers", partial))
    cards = "".join(f"<div class='metric'><small>{label}</small><strong>{value}</strong></div>" for label, value in metrics)
    parent = (f"<p><a href='../{run['parentId']}/index.html'>View survey before corrections</a></p>" if run["parentId"] else "")
    check = run.get("predictionVerification")
    checked = ""
    if check:
        figures = []
        for house in run["houses"]:
            item = house.get("predictionVerification") or {}
            if item.get("batchId") != check["id"]:
                continue
            if item.get("status") in ("unverified", "conflict"):
                best = next((shot for shot in house["shots"] if shot["attempt"] == item.get("bestAttempt")
                             and shot.get("filename")), None)
                if best:
                    photo = "photos/" + text(best["filename"])
                    status = VERIFY_STATUSES[item["status"]]
                    note = verification_reason(item)
                    figures.append(f"<figure><a href='{photo}'><img loading='lazy' src='{photo}' alt='Street View used to check this home'></a>"
                                   f"<figcaption><a href='houses/{house['id']}.html'>Home {house['order']} · {status}</a>"
                                   f"<br>{text(note)}</figcaption></figure>")
                continue
            if item.get("status") not in ("matched", "corrected"):
                continue
            for proof in item.get("evidence", []):
                photo = "photos/" + text(PurePosixPath(proof["photoUrl"]).name)
                crop = "zoom/" + text(PurePosixPath(proof["zoomUrl"]).name)
                figures.append(f"<figure><div class='photos'><a href='{photo}'><img loading='lazy' src='{photo}' alt='Original Street View photo of this home'></a>"
                               f"<a href='{crop}'><img loading='lazy' src='{crop}' alt='Close-up of the house number'></a></div>"
                               f"<figcaption><a href='houses/{house['id']}.html'>Home {house['order']} · Read {text(proof['literal'])}</a>"
                               f" · Photo {int(proof['attempt'])}</figcaption></figure>")
        gallery = f"<div class='verified-plates'>{''.join(figures)}</div>" if figures else ""
        checked = (f"<section class='card' id='verification'><h2>Estimated number verification</h2><p>Checked {int(check['done'])} / {int(check['total'])} homes · "
                   f"Matched in Street View {int(check['matched'])} · Corrected {int(check['corrected'])} · "
                   f"Unverified {int(check['unverified'])} · Conflicting readings {int(check['conflict'])}</p>{gallery}</section>")
    return page("Survey evidence", headline(run, "Survey evidence") + parent + checked + f"""
<div class="metrics">{cards}</div><section class="card"><figure><img class="plan" src="plan.png" alt="Survey area, home outlines, and arrival points" width="920" height="420">
<figcaption>Numbers show the order of capture · Dark green dots mark arrival points · Tan areas need review</figcaption></figure></section>
<section class="card scroll"><table><thead><tr><th>Home</th><th>House number</th><th>Result</th>
<th>Entrance coordinates</th><th>Photos</th></tr></thead><tbody>{''.join(rows)}</tbody></table></section>{gap_section}
<details><summary>Area and request details</summary><pre>{text(json.dumps({'selection': run['selection'], 'usage': run['usage']}, ensure_ascii=False, indent=2))}</pre></details>
""")


def marker(box, css_class, label):
    if not (box := image_box(box)):
        return ""
    x0, y0, x1, y1 = box
    return (f"<span class='mark {css_class}' role='img' aria-label='{label}' title='{label}' "
            f"style='left:{x0/10}%;top:{y0/10}%;width:{(x1-x0)/10}%;height:{(y1-y0)/10}%'></span>")


def google_view(pose):
    return "https://www.google.com/maps/@?" + urlencode({"api": 1, "map_action": "pano",
        "pano": pose["pano"], "viewpoint": f"{pose['point']['lat']},{pose['point']['lng']}",
        "heading": pose["heading"], "pitch": pose["pitch"], "fov": pose["fov"]})


def frame(shot, source):
    label = "Follow-up · Full facade" if shot["role"] == "exterior" and shot["attempt"] > 1 else ROLES[shot["role"]]
    angle = (shot.get("pose") or {}).get("viewAngle")
    if angle in ("frontal", "oblique"):
        label += " · Front view" if angle == "frontal" else " · Oblique view"
    trigger = f"<p>Reason for follow-up · {text(shown(shot['trigger']))}</p>" if shot.get("trigger") and shot["attempt"] > 1 else ""
    search = shot.get("search") or {}
    if search.get("captureSource") == "native":
        label += " · Google Street View"
    if search.get("basedOn"):
        trigger += f"<p>Based on photo {int(search['basedOn'])}</p>"
    rejected = "".join(f"<li>{location(stop['point'])} · {text(shown(stop['reason']))}</li>"
                       for stop in search.get("rejected", []))
    queries = " · ".join(location(point) for point in search.get("samples", []))
    checks = (f"<details><summary>Viewpoint search</summary><p>Locations checked · {text(queries)}</p>"
              f"<p>Eligible viewpoints · {len(search.get('cameras', []))}</p><ul>{rejected}</ul></details>") if "samples" in search else ""
    if not shot["filename"]:
        return f"<article><h2>{label}</h2>{trigger}<p>{text(shown(shot['state']))}</p>{checks}</article>"
    pose = shot["pose"]
    reading = shot["reading"] or {}
    openings = shot["openings"] or {}
    marks = marker(reading.get("box"), "", "Possible house number") + marker(openings.get("gate"), "opening", "Gate") + marker(openings.get("door"), "opening", "Front door")
    replay = f" · <a href='{text(google_view(pose))}'>Open in Google Street View</a>" if source == "google" else ""
    reason = f"<p>{text(shown(reading.get('reason')))} {text(reading.get('literal'))}</p>"
    zoom = reading.get("zoom")
    zoom_result = ""
    if zoom:
        crop = ""
        if zoom.get("filename"):
            path = text(zoom["filename"])
            crop = f"<a class='frame' href='../zoom/{path}'><img src='../zoom/{path}' alt='Enlarged house number evidence'></a>"
        literal = zoom.get("literal") or zoom.get("candidate") or shown_plate(zoom)
        literal = " ".join(value for value in (literal, zoom.get("streetMarking")) if value)
        detail = zoom.get("detail") or {}
        detail_label = "Original photo from another angle" if detail.get("purpose") == "obstruction_check" else "Original Street View close-up"
        native = f"<a href='../frontage/{text(detail['sha256'])}'>{detail_label}</a>" if detail.get("sha256") else ""
        observation = f"<p>{text(zoom['observation'])}</p>" if zoom.get("observation") else ""
        zoom_result = f"<h3>Number close-up</h3>{crop}<p>{text(shown(zoom['reason']))} <strong>{text(literal)}</strong></p>{native}{observation}"
    info = f"Street View position {location(pose['point'])} · Heading {pose['heading']}° · Pitch {pose['pitch']}° · Field of view {pose['fov']}°"
    return f"""<article><h2>{label}</h2><figure><div class="frame">
<img src="../photos/{shot['filename']}" alt="{label}" width="640" height="640">{marks}</div>
<figcaption>{text(pose.get('credit'))} · Image date {text(pose.get('date') or 'Unknown')}<br>{text(info)}</figcaption></figure>
{trigger}{reason}<a href="../photos/{shot['filename']}">Open original photo</a>{replay}{checks}{zoom_result}
<details><summary>Capture details</summary><small>Outline version {shot['outlineVersion']} · Captured {moment(shot['capturedAt'])}</small><pre>{text(shot['sha256'])}</pre></details></article>"""


CAMERA_ACTIONS = {"native": "Capture a number close-up", "reframe": "Reframe the photo", "move": "Change viewpoint",
                  "finish_surface": "Finish checking this entrance"}
CAMERA_FEEDBACK = {"outside_frame": "Target outside the frame", "outside_house": "The frame did not line up with this home",
                   "missing_region": "No target location", "same_view": "This photo is already saved",
                   "visited_station": "This viewpoint was already checked", "unknown_station": "This viewpoint is unavailable",
                   "reframe_limit": "This viewpoint has already been adjusted several times"}


def camera_panel(house):
    if not (steps := house.get("cameraSteps")):
        return ""
    rows = []
    photos = {shot["attempt"]: shot["filename"] for shot in house["shots"] if shot["filename"]}
    for entry in steps:
        request, result = entry["requested"], entry["result"]
        label = ("Adjusted · " if entry["repair"] else "") + CAMERA_ACTIONS.get(request.get("kind"), "Request photo")
        if request.get("fov") is not None:
            label += f" · {request['fov']:g}°"
        outcome = CAMERA_FEEDBACK.get(result.get("reason"), "")
        if result.get("minimumFov") is not None:
            outcome += f" · Widen this view to {result['minimumFov']:g}°"
        photo = result.get("photo") or {}
        if result["status"] == "ready":
            outcome = "Google returned no photo" if photo.get("state") == "no_image" else (
                "Switched to Google static Street View" if photo.get("source") == "static_fallback" else "Photo captured")
        link = ""
        if filename := photos.get(photo.get("attempt")):
            link = f" <a href='../photos/{text(filename)}'>Photo {int(photo['attempt'])}</a> · {photo['fov']:g}°"
        rows.append(f"<li><b>{text(label)}</b> {text(outcome)}{link}</li>")
    return "<section class='card'><h2>AI photo capture</h2><ol>" + "".join(rows) + "</ol></section>"


def household(run, house, prior_outlines):
    title = f"Home {house['order']}"
    result = house["result"] or {}
    gate_check = house.get("gateResult")
    gate_line = (f"<p>First pass · Street gate · {text(shown(gate_check['reason']))} {text(gate_check.get('plate'))}</p>"
                 if gate_check else "")
    prediction = result.get("prediction") if not shown_plate(house["effective"]) else None
    prediction_line = ""
    if prediction:
        anchors = " and ".join(f"home {item['order']} (No. {item['plate']})" for item in prediction["anchors"])
        prediction_line = f"<p class='notice'>Estimated number <strong>{text(prediction['plate'])}</strong> · Based on {text(anchors)}</p>"
    marking = f" · Street label {text(result['streetMarking'])}" if result.get("streetMarking") else ""
    if result.get("inscription") and result["inscription"] != result.get("plate"):
        marking += f" · Number as written {text(result['inscription'])}"
    shared = (f"<p>The first photo and the photo for home {text(result['sharedGateWith'])} showed the same gate. The boundary needs review.</p>"
              if result.get("sharedGateWith") else "")
    gate_match = (gate_check or {}).get("gateResolution") or {}
    if gate_match.get("status") == "distinct":
        gate_photo = next((s for s in house["shots"] if s["attempt"] == gate_match.get("attempt")), None)
        shared = "<p>Street View shows separate gates for the two neighboring homes."
        if gate_photo and gate_photo.get("filename"):
            shared += f" <a href='../photos/{text(gate_photo['filename'])}'>View the entrance photo</a>"
        shared += "</p>"
    boundary = house.get("gateBoundary") or {}
    if boundary.get("run") and boundary.get("views"):
        view = boundary["views"][0]
        shared += (f'<p>Boundary evidence · {text(boundary["cue"])} '
                   f'<a href="../../{text(boundary["run"])}/frontage/{text(view["sha256"])}">View original gate photo</a></p>')
    source_orders = house.get("previousOrders", [])
    source_note = f"<p>Original home order {text(', '.join(map(str, source_orders)))}</p>" if source_orders else ""
    entrance = house["entrance"] or {}
    review_lines = "".join(f"<li>{moment(review['at'])} · {text(shown(review['action']))} {text(review.get('literal'))} "
                           f"{text(shown(review['reason'])) if review.get('reason') else ''} {text(review.get('note'))} "
                           f"{location(review['point']) if review.get('point') else ''}</li>"
                           for review in house["reviews"])
    reviews = f"<section class='card'><h2>Manual review history</h2><ol>{review_lines}</ol></section>" if review_lines else ""
    samples = "".join(frame(shot, run["source"]) for shot in house["shots"])
    gate, door = entrance.get("gate"), entrance.get("door")
    effective = house["effective"]
    status = {"estimated": "Estimated", "verified": "Verified", "unlocated": "Location pending"}[effective["entranceStatus"]]
    previous = "".join(f"<a href='../../{h['run']}/houses/{h['house']}.html'>Earlier outline v{h['version']}</a> "
                       for h in house.get("derivedFrom", []) if h["run"] != run["id"] and h.get("hasEvidence"))
    header = headline(run, title, '<p><a href="../index.html">Back to survey evidence</a></p>')
    verification = verification_panel(house)
    return page(title, header + f"""
<section class="card"><h2>Current house number · {text(shown_plate(effective) or ('Estimated ' + str(prediction['plate']) if prediction else 'Pending review'))}</h2><p>{text(shown(effective['reason']))}</p>
<p>Arrival point ({status}) {location(effective['primary'])} · Outline version {house['outlineVersion']}</p>{source_note}{previous}
<h3>AI result · {text(shown(result.get('reason')))}</h3>
{gate_line}<p>Number read <strong>{text(shown_plate(result) or '—')}</strong>{marking}</p>{prediction_line}{shared}<p>Gate {location(gate)} · Front door {location(door)}</p>
<details><summary>Home outline and entrance evidence</summary><p><a href="../plan.png">View this home on the survey map</a></p><pre>{text(json.dumps({'geometry': house['geometry'], 'entrance': entrance, 'priorOutlines': prior_outlines}, ensure_ascii=False, indent=2))}</pre></details></section>
{verification}{camera_panel(house)}{reflection_panel(house)}{reviews}<div class="shots">{samples}</div>""")


def reflection_panel(house):
    reflection = house.get("cameraReflection") or {}
    if not reflection.get("technique"):
        return ""
    photos = {s["attempt"]: s for s in house["shots"] if s.get("filename")}
    photo = photos.get(reflection.get("evidenceAttempt"))
    if not photo or photo["sha256"] != reflection.get("evidenceDigest"):
        return ""
    source = f"<a href='../photos/{text(photo['filename'])}'>Photo {photo['attempt']} · Verified original</a>"
    contrast = photos.get(reflection.get("contrastAttempt"))
    if contrast and contrast["sha256"] == reflection.get("contrastDigest"):
        source += f" · <a href='../photos/{text(contrast['filename'])}'>Photo {contrast['attempt']} · Comparison photo</a>"
    return (f"<section class='card'><h2>What worked at this home</h2><p>{text(reflection.get('cue'))}</p><p>{text(reflection['technique'])}</p>"
            f"<p>{text(reflection.get('obstruction') or '')}</p>{source}</section>")


def verification_panel(house):
    check = house.get("predictionVerification")
    if not check:
        return ""
    figures = []
    for item in check.get("evidence", []):
        photo = text(PurePosixPath(item["photoUrl"]).name)
        crop = text(PurePosixPath(item["zoomUrl"]).name)
        figures.append(f"<figure><a href='../photos/{photo}'>Photo {int(item['attempt'])} · Original photo</a>"
                       f"<a class='frame' href='../zoom/{crop}'><img loading='lazy' src='../zoom/{crop}' alt='Independently read number close-up'></a>"
                       f"<figcaption>Read {text(item.get('literal'))}</figcaption></figure>")
    reason = check.get("reason")
    status = VERIFY_STATUSES.get(check["status"], "Awaiting verification")
    explanation = verification_reason(check) if reason and reason not in ("matched", "corrected") else ""
    best = next((s for s in house["shots"] if s["attempt"] == check.get("bestAttempt") and s["filename"]), None)
    best_link = f"<a href='../photos/{text(best['filename'])}'>View photo {best['attempt']} · Original Street View</a>" if best else ""
    return (f"<section class='card'><h2>Estimated number verification · {text(status)}</h2><p>Original estimate {text(check['expected'])} · "
            f"Read {text(check.get('observed') or '—')}</p><p>{text(explanation)} {best_link}</p>"
            f"<div class='shots'>{''.join(figures)}</div></section>")


def render_household(store, run, house):
    prior = [{"source": ref, "outlines": store.outlines(ref["run"], ref["house"], ref["version"])}
             for ref in house.get("derivedFrom", [])]
    return household(run, house, prior)


def write_reports(store, run_id):
    run = english_archive(store.snapshot(run_id))
    root = store.evidence / run_id
    for house in run["houses"]:
        atomic_bytes(root / "houses" / f"{house['id']}.html", render_household(store, run, house).encode())
    atomic_bytes(root / "plan.png", plan_image(run))
    atomic_bytes(root / "index.html", overview(run).encode())
