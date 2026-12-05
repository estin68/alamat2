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

from house_survey_geometry import SurveyGeometry, image_box
from house_survey_store import atomic_bytes
from survey_report_language import in_language, language, tr, write_language_script, write_report


REASONS = {
    "confirmed": "门牌已确认", "wrong_house": "号码或机位疑似属于邻户", "ambiguous": "号码或归属无法确定",
    "hint_mismatch": "独立读数与线索不同",
    "duplicate_number": "相邻户已有相同门牌，仍需核对归属",
    "conflicting_reads": "门牌读数有冲突",
    "independent_view_unavailable": "旧记录仅一个机位读清，可用已保存的原图和特写核实归属",
    "no_verified_plate": "已区分临街大门，固定门牌尚待核实",
    "partial_plate": "已确认门牌属于本户，仍有字符未读清",
    "unreadable": "有牌但字迹不清", "occluded": "入口或牌面被遮挡", "not_visible": "取景里未见门牌",
    "possible_no_plate": "屋门和大门均未看见门牌，可能未挂牌", "incomplete_views": "屋门或大门取景不足，门牌情况待核",
    "no_coverage": "这户门前无街景", "no_station": "没有对得准本户的机位", "no_image": "机位未返回照片",
    "uncertain_outline": "户框或临街归属待核", "unresolved_row": "房排待拆分", "satellite_gap": "卫星影像缺口",
    "correct": "人工确认", "corrected": "人工更正", "rejected": "人工标记错户",
    "located": "人工校正入口", "first_pass": "逐户首拍", "off_front_road": "机位偏离本户的临街道路",
    "too_far": "机位距离超过上限", "outside_frontage": "机位落在本户面宽以外",
    "blocked_sightline": "视线偏离临街边或穿过其他户框", "facade_out_of_frame": "屋门立面超出首照视野",
    "missing_facade": "缺少可定位的屋门立面", "angle_too_oblique": "机位角度过斜", "gate_out_of_frame": "临街大门超出视野",
}
REASONS_EN = {
    "confirmed": 'House number confirmed',
    "wrong_house": 'Number or viewpoint may belong to the neighbouring home',
    "ambiguous": 'Number or household assignment uncertain',
    "hint_mismatch": 'Independent reading differs from the lead',
    "duplicate_number": 'A neighbouring home has the same number. Check which entrance it belongs to.',
    "conflicting_reads": 'Conflicting house-number readings',
    "independent_view_unavailable": 'Only one viewpoint was legible in the earlier record. Use the saved original and close-up to check the entrance.',
    "no_verified_plate": 'Street-facing gates distinguished; house number still unverified',
    "partial_plate": 'Plate belongs to this home; some characters remain illegible',
    "unreadable": 'Plate visible but illegible',
    "occluded": 'Entrance or plate obstructed',
    "not_visible": 'No plate visible in this view',
    "possible_no_plate": 'No plate visible at either door or gate. There may be no sign.',
    "incomplete_views": 'Too few views of the door or gate to assess the number',
    "no_coverage": 'No Street View coverage in front of this home',
    "no_station": 'No viewpoint aligned with this home',
    "no_image": 'No image returned for this viewpoint',
    "uncertain_outline": 'Household outline or street frontage needs checking',
    "unresolved_row": 'Row awaits subdivision',
    "satellite_gap": 'Gap in satellite imagery',
    "correct": 'Confirmed by reviewer',
    "corrected": 'Corrected by reviewer',
    "rejected": 'Reviewer marked wrong home',
    "located": 'Entrance location corrected by reviewer',
    "first_pass": 'Initial household capture',
    "off_front_road": 'Camera is off this home’s frontage road',
    "too_far": 'Camera exceeds the distance limit',
    "outside_frontage": 'Camera is outside the home’s frontage',
    "blocked_sightline": 'Sightline misses the frontage or crosses another home',
    "facade_out_of_frame": 'Facade outside the first photo’s field of view',
    "missing_facade": 'No identifiable front-door facade',
    "angle_too_oblique": 'Viewpoint too oblique',
    "gate_out_of_frame": 'Street gate outside the frame',
}
ROLES = {"exterior": "整户外观首拍", "door": "入户门", "gate": "补拍 · 整个大门",
         "detail": "补拍 · 目标门牌特写", "alternate": "补拍 · 大门另一机位"}
ROLES_EN = {
    "exterior": 'First exterior view',
    "door": 'Front door',
    "gate": 'Additional view · full gate',
    "detail": 'Additional view · house-number close-up',
    "alternate": 'Additional view · gate from another position',
}
VERIFY_STATUSES = {"matched": "实拍相符", "corrected": "已按实拍更正", "unverified": "仍待核实",
                   "conflict": "发现不同读数，归属或号码待核", "pending": "等待核实", "running": "正在核实"}
VERIFY_STATUSES_EN = {
    "matched": 'Matches photographic evidence',
    "corrected": 'Corrected from photographic evidence',
    "unverified": 'Still unverified',
    "conflict": 'Readings differ; number or ownership unresolved',
    "pending": 'Awaiting verification',
    "running": 'Verification in progress',
}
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
    return tr(REASONS, REASONS_EN).get(value, value or tr('等待处理', 'Pending'))


def verification_reason(check):
    note = check.get("observation")
    reason = shown(check.get("reason"))
    if note and check.get("reason") == "unreadable":
        return f"{reason}{tr('。', '. ')}{note}"
    return note or reason


def moment(value):
    if value is None:
        return ""
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds")


def location(value):
    if not value:
        return tr('待定位', 'Location pending')
    return f"{value['lat']:.7f}, {value['lng']:.7f}"


def page(title, body):
    return f"""<!doctype html><html lang="{language.get()}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{text(title)} · Alamat</title><style>{STYLE}</style></head><body><main>{body}</main></body></html>"""


def headline(run, title, back=""):
    source = "Google Maps / Street View" if run["source"] == "google" else tr('模拟街区 · 合成影像', 'Simulated neighbourhood · synthetic imagery')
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
        value = shown_plate(result) or (f"{tr('推测', 'Inferred')} {prediction['plate']}" if prediction else "—")
        status = shown(result["reason"])
        verification = house.get("predictionVerification")
        if verification and not result.get("visiblePrefix"):
            status = tr(VERIFY_STATUSES, VERIFY_STATUSES_EN).get(verification["status"], status)
            if verification["status"] == "conflict" and verification.get("evidence"):
                literals = dict.fromkeys(item["literal"] for item in verification["evidence"])
                status += f" {tr('· 照片读数', '· photo reading')} " + tr('、', ', ').join(literals)
            if verification["status"] == "unverified" and verification.get("reason"):
                status += " · " + verification_reason(verification)
        if review:
            status += f" {tr('· 已复核', '· reviewed')}"
        entrance = arrival(house)
        rows.append(f"<tr><td><a href='houses/{house['id']}.html'>{tr('第 {} 户', 'Home {}', house['order'])}</a></td>"
                    f"<td>{text(value)}</td><td>{text(status)}</td><td>{location(entrance)}</td>"
                    f"<td>{sum(bool(shot['filename']) for shot in house['shots'])}</td></tr>")
    if not rows:
        rows.append(f"<tr><td colspan='5'>{tr('这个选区未找到可拍摄的独立户框。', 'No individual household outlines were available to photograph in this area.')}</td></tr>")
    gaps = "".join(f"<li>{text(shown(gap['issue']))} · {text(gap.get('anchor') or '')}</li>" for gap in run["gaps"])
    gap_section = f"<section class='card'><h2>{tr('待核区段', 'Sections awaiting review')}</h2><ul>{gaps}</ul></section>" if gaps else ""
    progress = run["progress"]
    confirmed = sum(house["effective"]["plateStatus"] == "confirmed" for house in run["houses"])
    predicted = sum(bool((house["result"] or {}).get("prediction")) and not shown_plate(house["effective"])
                    for house in run["houses"])
    partial = sum(bool(house["effective"].get("visiblePrefix")) for house in run["houses"])
    metrics = [(tr('目标户', 'Target homes'), progress["total"]), (tr('首照已处理', 'Initial photos processed'), progress["captured"]), (tr('识别已处理', 'Readings processed'), progress["read"]),
               (tr('已确认门牌', 'Verified house numbers'), confirmed), (tr('推测门牌', 'Inferred house numbers'), predicted)]
    if partial:
        metrics.append((tr('部分读清', 'Partially legible'), partial))
    cards = "".join(f"<div class='metric'><small>{label}</small><strong>{value}</strong></div>" for label, value in metrics)
    parent = (f"<p><a href='../{run['parentId']}/index.html'>{tr('查看修正前调查', 'View previous survey')}</a></p>" if run["parentId"] else "")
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
                    status = tr(VERIFY_STATUSES, VERIFY_STATUSES_EN)[item["status"]]
                    note = verification_reason(item)
                    figures.append(f"<figure><a href='{photo}'><img loading='lazy' src='{photo}' alt='{tr('本户核实时的街景', 'Street View image used to verify this home')}'></a>"
                                   f"<figcaption><a href='houses/{house['id']}.html'>{tr('第 {} 户', 'Home {}', house['order'])} · {status}</a>"
                                   f"<br>{text(note)}</figcaption></figure>")
                continue
            if item.get("status") not in ("matched", "corrected"):
                continue
            for proof in item.get("evidence", []):
                photo = "photos/" + text(PurePosixPath(proof["photoUrl"]).name)
                crop = "zoom/" + text(PurePosixPath(proof["zoomUrl"]).name)
                figures.append(f"<figure><div class='photos'><a href='{photo}'><img loading='lazy' src='{photo}' alt='{tr('该户街景原图', 'Original Street View image of this home')}'></a>"
                               f"<a href='{crop}'><img loading='lazy' src='{crop}' alt='{tr('固定门牌特写', 'Close-up of the house-number plate')}'></a></div>"
                               f"<figcaption><a href='houses/{house['id']}.html'>{tr('第 {} 户 · 实读', 'Home {} · reading', house['order'])} {text(proof['literal'])}</a>"
                               f" {tr('· 第', '· photo')} {int(proof['attempt'])} {tr('张', '')}</figcaption></figure>")
        gallery = f"<div class='verified-plates'>{''.join(figures)}</div>" if figures else ""
        checked = (f"<section class='card' id='verification'><h2>{tr('推测门牌复核', 'Inferred number verification')}</h2><p>{tr('已处理', 'Processed')} {int(check['done'])} / {int(check['total'])} {tr('户 ·', '·')} "
                   f"{tr('实拍相符', 'Matches photographic evidence')} {int(check['matched'])} {tr('· 已更正', '· corrected')} {int(check['corrected'])} · "
                   f"{tr('未核实', 'Unverified')} {int(check['unverified'])} {tr('· 不同读数待核', '· conflicting readings')} {int(check['conflict'])}</p>{gallery}</section>")
    return page(tr('逐户证据', 'Household evidence'), headline(run, tr('逐户证据', 'Household evidence')) + parent + checked + f"""
<div class="metrics">{cards}</div><section class="card"><figure><img class="plan" src="plan.png" alt="{tr('选区、分户框与到达点', 'Survey area, household outlines and arrival points')}" width="920" height="420">
<figcaption>{tr('编号为拍摄顺序 · 深绿点为到达点 · 浅棕区为待核范围', 'Numbers show capture order. Dark green dots mark arrival points. Tan areas await review.')}</figcaption></figure></section>
<section class="card scroll"><table><thead><tr><th>{tr('户序', 'Home')}</th><th>{tr('门牌', 'House number')}</th><th>{tr('结论', 'Finding')}</th>
<th>{tr('入口经纬度', 'Entrance coordinates')}</th><th>{tr('照片', 'Photos')}</th></tr></thead><tbody>{''.join(rows)}</tbody></table></section>{gap_section}
<details><summary>{tr('选区与请求记录', 'Survey area and request log')}</summary><pre>{text(json.dumps({'selection': run['selection'], 'usage': run['usage']}, ensure_ascii=False, indent=2))}</pre></details>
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
    label = tr('补拍 · 整户外观', 'Additional view · full exterior') if shot["role"] == "exterior" and shot["attempt"] > 1 else tr(ROLES, ROLES_EN)[shot["role"]]
    angle = (shot.get("pose") or {}).get("viewAngle")
    if angle in ("frontal", "oblique"):
        label += f" {tr('· 正面', '· front view')}" if angle == "frontal" else f" {tr('· 斜角', '· oblique view')}"
    trigger = f"<p>{tr('补拍原因 ·', 'Reason for another capture ·')} {text(shown(shot['trigger']))}</p>" if shot.get("trigger") and shot["attempt"] > 1 else ""
    search = shot.get("search") or {}
    if search.get("captureSource") == "native":
        label += f" {tr('· Google 原生街景', '· native Google Street View')}"
    if search.get("basedOn"):
        trigger += f"<p>{tr('依据第', 'Based on photo')} {int(search['basedOn'])} {tr('张', '')}</p>"
    rejected = "".join(f"<li>{location(stop['point'])} · {text(shown(stop['reason']))}</li>"
                       for stop in search.get("rejected", []))
    queries = " · ".join(location(point) for point in search.get("samples", []))
    checks = (f"<details><summary>{tr('机位查询记录', 'Viewpoint search log')}</summary><p>{tr('搜索位置 ·', 'Search locations ·')} {text(queries)}</p>"
              f"<p>{tr('合格机位', 'Eligible camera positions')} {len(search.get('cameras', []))} {tr('个', '')}</p><ul>{rejected}</ul></details>") if "samples" in search else ""
    if not shot["filename"]:
        return f"<article><h2>{label}</h2>{trigger}<p>{text(shown(shot['state']))}</p>{checks}</article>"
    pose = shot["pose"]
    reading = shot["reading"] or {}
    openings = shot["openings"] or {}
    marks = marker(reading.get("box"), "", tr('门牌候选', 'Candidate house-number plate')) + marker(openings.get("gate"), "opening", "Gate") + marker(openings.get("door"), "opening", tr('入户门', 'Front door'))
    replay = f" · <a href='{text(google_view(pose))}'>{tr('Google 当前街景', 'Current Google Street View')}</a>" if source == "google" else ""
    reason = f"<p>{text(shown(reading.get('reason')))} {text(reading.get('literal'))}</p>"
    zoom = reading.get("zoom")
    zoom_result = ""
    if zoom:
        crop = ""
        if zoom.get("filename"):
            path = text(zoom["filename"])
            crop = f"<a class='frame' href='../zoom/{path}'><img src='../zoom/{path}' alt='{tr('放大的门牌证据', 'Enlarged house-number evidence')}'></a>"
        literal = zoom.get("literal") or zoom.get("candidate") or shown_plate(zoom)
        literal = " ".join(value for value in (literal, zoom.get("streetMarking")) if value)
        detail = zoom.get("detail") or {}
        detail_label = tr('换角度原图', 'Original alternate view') if detail.get("purpose") == "obstruction_check" else tr('街景特写原图', 'Original Street View close-up')
        native = f"<a href='../frontage/{text(detail['sha256'])}'>{detail_label}</a>" if detail.get("sha256") else ""
        observation = f"<p>{text(zoom['observation'])}</p>" if zoom.get("observation") else ""
        zoom_result = f"<h3>{tr('门牌特写', 'House-number close-up')}</h3>{crop}<p>{text(shown(zoom['reason']))} <strong>{text(literal)}</strong></p>{native}{observation}"
    info = f"{tr('街景机位', 'Camera position')} {location(pose['point'])} {tr('· 朝向', '· heading')} {pose['heading']}{tr('° · 俯仰', '° · pitch')} {pose['pitch']}{tr('° · 视角', '° · field of view')} {pose['fov']}°"
    return f"""<article><h2>{label}</h2><figure><div class="frame">
<img src="../photos/{shot['filename']}" alt="{label}" width="640" height="640">{marks}</div>
<figcaption>{text(pose.get('credit'))} {tr('· 影像日期', '· imagery date')} {text(pose.get('date') or tr('未提供', 'unavailable'))}<br>{text(info)}</figcaption></figure>
{trigger}{reason}<a href="../photos/{shot['filename']}">{tr('打开原图', 'Open original photo')}</a>{replay}{checks}{zoom_result}
<details><summary>{tr('取证记录', 'Evidence record')}</summary><small>{tr('户框版本', 'Outline version')} {shot['outlineVersion']} {tr('· 取景', '· captured')} {moment(shot['capturedAt'])}</small><pre>{text(shot['sha256'])}</pre></details></article>"""


CAMERA_ACTIONS = {"native": "放大拍门牌", "reframe": "调整构图", "move": "换机位",
                  "finish_surface": "结束检查这处入口"}
CAMERA_ACTIONS_EN = {
    "native": 'Zoom in on the house number',
    "reframe": 'Reframe the shot',
    "move": 'Change viewpoint',
    "finish_surface": 'Finish checking this entrance',
}
CAMERA_FEEDBACK = {"outside_frame": "目标超出画面", "outside_house": "区域未能对准本户",
                   "missing_region": "缺少要拍的位置", "same_view": "已有同样的照片",
                   "visited_station": "这个机位已查看", "unknown_station": "当前机位不可用",
                   "reframe_limit": "同一机位已多次调整"}
CAMERA_FEEDBACK_EN = {
    "outside_frame": 'Target outside frame',
    "outside_house": 'Selected region misses this home',
    "missing_region": 'No capture region specified',
    "same_view": 'An identical view already exists',
    "visited_station": 'Viewpoint already checked',
    "unknown_station": 'Viewpoint unavailable',
    "reframe_limit": 'Reframing limit reached for this viewpoint',
}


def camera_panel(house):
    if not (steps := house.get("cameraSteps")):
        return ""
    rows = []
    photos = {shot["attempt"]: shot["filename"] for shot in house["shots"] if shot["filename"]}
    for entry in steps:
        request, result = entry["requested"], entry["result"]
        label = (f"{tr('调整后 ·', 'After adjustment ·')} " if entry["repair"] else "") + tr(CAMERA_ACTIONS, CAMERA_ACTIONS_EN).get(request.get("kind"), tr('请求取景', 'Capture requested'))
        if request.get("fov") is not None:
            label += f" · {request['fov']:g}°"
        outcome = tr(CAMERA_FEEDBACK, CAMERA_FEEDBACK_EN).get(result.get("reason"), "")
        if result.get("minimumFov") is not None:
            outcome += f"{tr('。同一机位可调至', '. Minimum field of view here:')} {result['minimumFov']:g}°"
        photo = result.get("photo") or {}
        if result["status"] == "ready":
            outcome = tr('Google 没返回照片', 'Google returned no photo') if photo.get("state") == "no_image" else (
                tr('改用 Google 静态街景', 'Used static Google Street View instead') if photo.get("source") == "static_fallback" else tr('已取景', 'Photo captured'))
        link = ""
        if filename := photos.get(photo.get("attempt")):
            link = f" <a href='../photos/{text(filename)}'>{tr('第 {} 张', 'Photo {}', int(photo['attempt']))}</a> · {photo['fov']:g}°"
        rows.append(f"<li><b>{text(label)}</b> {text(outcome)}{link}</li>")
    return f"<section class='card'><h2>{tr('AI 取景过程', 'AI capture history')}</h2><ol>" + "".join(rows) + "</ol></section>"


def household(run, house, prior_outlines):
    title = tr('第 {} 户', 'Home {}', house['order'])
    result = house["result"] or {}
    gate_check = house.get("gateResult")
    gate_line = (f"<p>{tr('第一轮外部 gate ·', 'First pass at the outer gate ·')} {text(shown(gate_check['reason']))} {text(gate_check.get('plate'))}</p>"
                 if gate_check else "")
    prediction = result.get("prediction") if not shown_plate(house["effective"]) else None
    prediction_line = ""
    if prediction:
        anchors = f" {tr('与', 'and')} ".join(f"{tr('第 {} 户', 'Home {}', item['order'])} {item['plate']}" for item in prediction["anchors"])
        prediction_line = f"<p class='notice'>{tr('推测门牌', 'Inferred house numbers')} <strong>{text(prediction['plate'])}</strong> {tr('· 按', '· inferred from')} {text(anchors)} {tr('的编号规律', 'and their numbering sequence')}</p>"
    marking = f" {tr('· 街道标记', '· street marking')} {text(result['streetMarking'])}" if result.get("streetMarking") else ""
    if result.get("inscription") and result["inscription"] != result.get("plate"):
        marking += f" {tr('· 牌面原文', '· original inscription')} {text(result['inscription'])}"
    shared = (f"<p>{tr('首拍和第', 'The first photo and home')} {text(result['sharedGateWith'])} {tr('户取到了同一个 gate，户框归属待核。', 'show the same gate. The household assignment needs checking.')}</p>"
              if result.get("sharedGateWith") else "")
    gate_match = (gate_check or {}).get("gateResolution") or {}
    if gate_match.get("status") == "distinct":
        gate_photo = next((s for s in house["shots"] if s["attempt"] == gate_match.get("attempt")), None)
        shared = f"<p>{tr('已在街景中区分相邻两户的大门。', 'Street View distinguishes the two neighbouring gates.')}"
        if gate_photo and gate_photo.get("filename"):
            shared += f" <a href='../photos/{text(gate_photo['filename'])}'>{tr('查看这户的入口照片', 'View this home’s entrance photo')}</a>"
        shared += "</p>"
    boundary = house.get("gateBoundary") or {}
    if boundary.get("run") and boundary.get("views"):
        view = boundary["views"][0]
        shared += (f'<p>{tr('分户依据 ·', 'Boundary evidence ·')} {text(boundary["cue"])} '
                   f'<a href="../../{text(boundary["run"])}/frontage/{text(view["sha256"])}">{tr('查看大门原图', 'View original gate photo')}</a></p>')
    source_orders = house.get("previousOrders", [])
    source_note = f"<p>{tr('原户序', 'Original home order')} {text(tr('、', ', ').join(map(str, source_orders)))}</p>" if source_orders else ""
    entrance = house["entrance"] or {}
    review_lines = "".join(f"<li>{moment(review['at'])} · {text(shown(review['action']))} {text(review.get('literal'))} "
                           f"{text(shown(review['reason'])) if review.get('reason') else ''} {text(review.get('note'))} "
                           f"{location(review['point']) if review.get('point') else ''}</li>"
                           for review in house["reviews"])
    reviews = f"<section class='card'><h2>{tr('人工复核记录', 'Reviewer history')}</h2><ol>{review_lines}</ol></section>" if review_lines else ""
    samples = "".join(frame(shot, run["source"]) for shot in house["shots"])
    gate, door = entrance.get("gate"), entrance.get("door")
    effective = house["effective"]
    status = {"estimated": tr('估算', 'estimated'), "verified": tr('已核实', 'verified'), "unlocated": tr('待定位', 'Location pending')}[effective["entranceStatus"]]
    previous = "".join(f"<a href='../../{h['run']}/houses/{h['house']}.html'>{tr('先前户框 v', 'Previous outline v')}{h['version']}</a> "
                       for h in house.get("derivedFrom", []) if h["run"] != run["id"] and h.get("hasEvidence"))
    header = headline(run, title, f'<p><a href="../index.html">{tr('返回逐户证据', 'Back to household evidence')}</a></p>')
    verification = verification_panel(house)
    return page(title, header + f"""
<section class="card"><h2>{tr('当前门牌 ·', 'Current house number ·')} {text(shown_plate(effective) or (f'{tr('推测', 'Inferred')} ' + str(prediction['plate']) if prediction else tr('待核','pending review')))}</h2><p>{text(shown(effective['reason']))}</p>
<p>{tr('默认入口（{}）', 'Default entrance ({})', status)} {location(effective['primary'])} {tr('· 户框版本', '· outline version')} {house['outlineVersion']}</p>{source_note}{previous}
<h3>{tr('AI 结论 ·', 'AI assessment ·')} {text(shown(result.get('reason')))}</h3>
{gate_line}<p>{tr('实读门牌', 'Observed house number')} <strong>{text(shown_plate(result) or '—')}</strong>{marking}</p>{prediction_line}{shared}<p>Gate {location(gate)} {tr('· 入户门', '· front door')} {location(door)}</p>
<details><summary>{tr('户框与入口依据', 'Evidence for the outline and entrance')}</summary><p><a href="../plan.png">{tr('查看这户在整批户框中的位置', 'Find this home in the survey plan')}</a></p><pre>{text(json.dumps({'geometry': house['geometry'], 'entrance': entrance, 'priorOutlines': prior_outlines}, ensure_ascii=False, indent=2))}</pre></details></section>
{verification}{camera_panel(house)}{reflection_panel(house)}{reviews}<div class="shots">{samples}</div>""")


def reflection_panel(house):
    reflection = house.get("cameraReflection") or {}
    if not reflection.get("technique"):
        return ""
    photos = {s["attempt"]: s for s in house["shots"] if s.get("filename")}
    photo = photos.get(reflection.get("evidenceAttempt"))
    if not photo or photo["sha256"] != reflection.get("evidenceDigest"):
        return ""
    source = f"<a href='../photos/{text(photo['filename'])}'>{tr('第 {} 张成功原图', 'Successful original photo {}', photo['attempt'])}</a>"
    contrast = photos.get(reflection.get("contrastAttempt"))
    if contrast and contrast["sha256"] == reflection.get("contrastDigest"):
        source += f" · <a href='../photos/{text(contrast['filename'])}'>{tr('第 {} 张对照原图', 'Comparison photo {}', contrast['attempt'])}</a>"
    return (f"<section class='card'><h2>{tr('这户的取景经验', 'Framing lessons from this home')}</h2><p>{text(reflection.get('cue'))}</p><p>{text(reflection['technique'])}</p>"
            f"<p>{text(reflection.get('obstruction') or '')}</p>{source}</section>")


def verification_panel(house):
    check = house.get("predictionVerification")
    if not check:
        return ""
    figures = []
    for item in check.get("evidence", []):
        photo = text(PurePosixPath(item["photoUrl"]).name)
        crop = text(PurePosixPath(item["zoomUrl"]).name)
        figures.append(f"<figure><a href='../photos/{photo}'>{tr('第 {} 张原图', 'Original photo {}', int(item['attempt']))}</a>"
                       f"<a class='frame' href='../zoom/{crop}'><img loading='lazy' src='../zoom/{crop}' alt='{tr('独立复读的门牌特写', 'House-number close-up used for an independent reading')}'></a>"
                       f"<figcaption>{tr('实读', 'Observed')} {text(item.get('literal'))}</figcaption></figure>")
    reason = check.get("reason")
    status = tr(VERIFY_STATUSES, VERIFY_STATUSES_EN).get(check["status"], tr('等待核实', 'Awaiting verification'))
    explanation = verification_reason(check) if reason and reason not in ("matched", "corrected") else ""
    best = next((s for s in house["shots"] if s["attempt"] == check.get("bestAttempt") and s["filename"]), None)
    best_link = f"<a href='../photos/{text(best['filename'])}'>{tr('查看第', 'View photo')} {best['attempt']} {tr('张现场原图', 'from the site')}</a>" if best else ""
    return (f"<section class='card'><h2>{tr('推测门牌复核 ·', 'Inferred number verification ·')} {text(status)}</h2><p>{tr('原预测', 'Initial estimate')} {text(check['expected'])} · "
            f"{tr('实读', 'Observed')} {text(check.get('observed') or '—')}</p><p>{text(explanation)} {best_link}</p>"
            f"<div class='shots'>{''.join(figures)}</div></section>")


def write_reports(store, run_id):
    run = store.snapshot(run_id)
    root = store.evidence / run_id
    write_language_script(root)
    for house in run["houses"]:
        prior = [{"source": ref, "outlines": store.outlines(ref["run"], ref["house"], ref["version"])}
                 for ref in house.get("derivedFrom", [])]
        for locale in ("en", "zh-Hans"):
            with in_language(locale):
                write_report(root / "houses" / f"{house['id']}.html", household(run, house, prior),
                             "../survey-report-language.js")
    atomic_bytes(root / "plan.png", plan_image(run))
    for locale in ("en", "zh-Hans"):
        with in_language(locale):
            write_report(root / "index.html", overview(run), "survey-report-language.js")
