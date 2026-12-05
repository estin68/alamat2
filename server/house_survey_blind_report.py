"""Render the paired Street View evidence locally, retaining the original photographs and their credits."""

import argparse
import csv
import json
import sqlite3
from collections import Counter
from contextlib import closing
from html import escape
from io import BytesIO
from pathlib import Path
from shutil import copyfile
from urllib.parse import urlencode

from house_survey_blind_capture import load
from house_survey_camera import focused_pixels
from house_survey_google import open_frame, world
from house_survey_store import atomic_bytes
from survey_report_language import in_language, language, tr, write_language_script, write_report

ARMS = ("A", "B")
STATUS = {
    "correct": "门牌与入口吻合",
    "unread": "未读出",
    "wrong_text": "门牌文字有误",
    "wrong_house": "读到邻户",
    "ownership_unknown": "归属待核",
    "unscored_read": "读到门牌，未有封存答案",
    "prediction_only": "仅有推测",
    "no_coverage": "无可用机位",
}
STATUS_EN = {
    "correct": 'House number and entrance match',
    "unread": 'Unread',
    "wrong_text": 'House-number text incorrect',
    "wrong_house": 'Neighbouring home read',
    "ownership_unknown": 'Household assignment unverified',
    "unscored_read": 'Plate read; no sealed reference',
    "prediction_only": 'Inference only',
    "no_coverage": 'No usable viewpoint',
}
REASON = {
    "confirmed": "通过门面与裁切复读",
    "hidden": "入口或牌面被遮挡",
    "uncertain": "画面不足以判断",
    "clear_no_marker": "可见范围内未找到固定牌",
    "blurred": "有牌，字迹模糊",
    "reads_disagree": "原图和裁切读数不一致",
    "ownership_uncertain": "未核实与该入口的连接",
    "different_house": "取景落在另一户",
    "no_visible_pano": "没有正对这个入口的可用街景",
    "legible": "读数未通过完整复核",
}
REASON_EN = {
    "confirmed": 'Facade and crop readings agree',
    "hidden": 'Entrance or plate obstructed',
    "uncertain": 'Insufficient visual evidence',
    "clear_no_marker": 'No fixed plate found in the visible area',
    "blurred": 'Plate present but blurred',
    "reads_disagree": 'Original and crop readings disagree',
    "ownership_uncertain": 'Plate’s link to this entrance unverified',
    "different_house": 'View shows a different home',
    "no_visible_pano": 'No usable Street View facing this entrance',
    "legible": 'Reading did not pass full verification',
}
DIFFERENCE = {
    "score": "准确率有差异",
    "reading": "读数或归属有差异",
    "spelling": "牌面写法有差异",
    "unread_reason": "两组未读原因不同",
}
DIFFERENCE_EN = {
    "score": 'Different scores',
    "reading": 'Different readings or household assignments',
    "spelling": 'Different transcriptions of the plate',
    "unread_reason": 'Different reasons for unreadable numbers',
}
SHADES = {
    "both": "两组均读对",
    "a": "仅 A 读对",
    "b": "仅 B 读对",
    "wrong": "错号或邻户",
    "unread": "有答案，两组未读对",
    "extra": "读到，缺封存答案",
    "unknown": "缺封存答案",
}
SHADES_EN = {
    "both": 'Both groups correct',
    "a": 'Only A correct',
    "b": 'Only B correct',
    "wrong": 'Wrong number or home',
    "unread": 'Reference available; neither group correct',
    "extra": 'Read without a sealed reference',
    "unknown": 'No sealed reference',
}
LABEL = {"A": "原有拍法", "B": "加入第 3 路经验"}
LABEL_EN = {
    "A": 'Original capture method',
    "B": 'Using lessons from Street 3',
}


def safe(value):
    return escape(str(value), quote=True)


def layout(title, css, body):
    return f"""<!doctype html><html lang="{language.get()}"><head><meta charset="utf-8"><meta name="viewport"
        content="width=device-width,initial-scale=1"><title>{safe(title)}</title><link rel="stylesheet"
        href="{css}"></head><body><main>{body}</main></body></html>"""


def display(r):
    status = safe(tr(STATUS, STATUS_EN)[r["status"]])
    return f"<b>{safe(r['plate'])}</b> <small>{status}</small>" if r["plate"] else status


def tone(row):
    a, b = (row["arms"][arm]["status"] for arm in ARMS)
    if a == "correct" or b == "correct":
        return "both" if a == b else "a" if a == "correct" else "b"
    if "wrong_text" in (a, b) or "wrong_house" in (a, b):
        return "wrong"
    if row["truth"]["plate"]:
        return "unread"
    return "extra" if "unscored_read" in (a, b) else "unknown"


def map_xy(point, config):
    x, y = world(point["lng"], point["lat"])
    cx, cy = world(*config["center"])
    scale = config["scale"] / 2 ** (20 - config["zoom"])
    return (50 + 100 * (x - cx) * scale / config["width"], 50 + 100 * (y - cy) * scale / config["height"])


def mapped(root, rows):
    config = load(root / "report" / "map-config.json")
    dots = []
    for r in rows:
        key = r["id"]
        x, y = map_xy(r["point"], config)
        verified = next(
            (r["arms"][arm]["plate"] for arm in ARMS if r["arms"][arm]["status"] == "correct"), None
        )
        label = f"{key}{tr('，', ', ')}{tr(SHADES, SHADES_EN)[tone(r)]}" + (f"{tr('，门牌', ', house number')} {verified}" if verified else "")
        plaque = f'<span class="plaque side-{r["side"]}">{safe(verified)}</span>' if verified else ""
        dots.append(
            f'<a class="pin {tone(r)}" href="report/houses/{key}.html" title="{safe(label)}" '
            f'aria-label="{safe(label)}" style="left:{x:.3f}%;top:{y:.3f}%">{plaque}</a>'
        )
    legend = "".join(f'<span><i class="{t}"></i>{s}</span>' for t, s in tr(SHADES, SHADES_EN).items())
    return (
        f'<div class="map"><img src="report/google-map.png" alt="{tr('Google Maps 卫星图，标出两条路的入口', 'Google satellite map with entrances on both streets')}">'
        + "".join(dots)
        + '</div><div class="legend">'
        + legend
        + "</div>"
    )


def image(path, caption, base="../../", cls=""):
    if not path:
        return f'<div class="empty">{safe(caption)}</div>'
    url = base + safe(path)
    return (
        f'<figure class="{cls}"><a href="{url}"><img src="{url}" alt="{safe(caption)}"></a>'
        f"<figcaption>{safe(caption)}</figcaption></figure>"
    )


def street_url(shot):
    pose = shot["pose"]
    return "https://www.google.com/maps/@?" + urlencode(
        {
            "api": 1,
            "map_action": "pano",
            "pano": pose["pano"],
            "heading": pose["heading"],
            "pitch": pose["pitch"],
            "fov": pose["fov"],
        }
    )


def detail_evidence(root, reading):
    shots = reading["shots"]
    if reading["crop"]:
        return shots[reading["confirmedShot"] - 1], reading["crop"], tr('相机读到的固定牌面', 'Fixed plate read by the camera')
    for index, shot in reversed(list(enumerate(shots, 1))):
        crop = root / "trial" / "arms" / reading["arm"] / reading["id"] / f"crop-{index}.png"
        if crop.is_file():
            return shot, str(crop.relative_to(root)), tr('两次读数有分歧的裁切', 'Crop with conflicting readings')
    marked = [shot for shot in shots if shot["box"]]
    if marked:
        best = min(marked, key=lambda shot: (shot["pose"]["fov"], shot["source"] != "native"))
        output = root / "report" / "candidate-crops" / f"{reading['id']}-{reading['arm']}.png"
        with open_frame((root / best["file"]).read_bytes(), native=True) as frame:
            crop, _ = focused_pixels(frame, best["box"], padding=0.8)
        with crop, BytesIO() as buffer:
            crop.save(buffer, "PNG")
            atomic_bytes(output, buffer.getvalue())
        return best, str(output.relative_to(root)), tr('相机定位的疑似牌面，尚未核实', 'Candidate plate located by the camera; unverified')
    if len(shots) > 1:
        best = min(shots[1:], key=lambda shot: shot["pose"]["fov"])
        return best, best["file"], tr('最近的细节取景', 'Closest detailed view')
    return shots[0] if shots else None, None, tr('无可核实的门牌特写', 'No verifiable close-up of the plate')


def card(root, row, arm):
    r = row["arms"][arm]
    shots = r["shots"]
    best, detail, detail_label = detail_evidence(root, r)
    front = shots[0]["file"] if shots else r.get("overview")
    reason = tr(REASON, REASON_EN).get(r["reason"], r["reason"])
    photos = image(front, tr('首次门面取景', 'Initial frontage photo')) + image(
        detail, detail_label if detail else tr('无可核实的门牌特写', 'No verifiable close-up of the plate'), cls="detail" if r["crop"] else ""
    )
    link = f'<a href="{safe(street_url(best))}">{tr('在 Google 街景看此角度 ↗', 'Open this angle in Google Street View ↗')}</a>' if best else ""
    steps = "".join(
        image(s["file"], f"{tr('第 {} 张', 'Photo {}', i)} · {s['pose']['fov']:.0f}° · {tr(REASON, REASON_EN).get(s['reason'], s['reason'])}")
        for i, s in enumerate(shots, 1)
    )
    return (
        f'<article class="arm"><h3>{tr('组', 'Group')} {arm} <small>{tr(LABEL, LABEL_EN)[arm]}</small></h3>'
        f'<div class="reading">{display(r)}</div><p class="why">{safe(reason)}</p><div class="photos">{photos}</div>'
        f"<footer>{len(shots)} {tr('张取景 ·', 'photos ·')} {r['previews']} {tr('张预览', 'previews')} {link}</footer>"
        f'<details><summary>{tr('查看全部原图', 'View all original photos')}</summary><div class="steps">{steps}</div></details></article>'
    )


def house_page(root, row):
    key = row["id"]
    truth = row["truth"]
    reference = (
        f"{tr('独立复核门牌', 'Independently verified house number')} <strong>{safe(truth['plate'])}</strong>"
        if truth["plate"]
        else tr('独立参照未能核实完整门牌', 'Independent reference could not verify the full number')
    )
    types = tr(DIFFERENCE, DIFFERENCE_EN).get(row["differenceKind"], tr('两组结论一致', 'Both groups agree'))
    gate_info = tr('、', ', ').join(row["outlines"]) or tr('卫星自动分户未匹配到此入口', 'No automatic satellite outline matched this entrance')
    location = row["point"]
    reference_images = (
        image(truth.get("crop") if truth["plate"] else None, tr('封存的门牌裁切', 'Sealed reference crop'), cls="proof")
        if truth["plate"]
        else ""
    )
    link = f'<a href="../../report.html#results">{tr('返回两条路的结果', 'Back to results for both streets')}</a>'
    body = (
        f'<nav>{link}</nav><section id="comparison"><header><p class="eyebrow">Jalan Desa Temiang {row["street"]}</p>'
        f'<h1>{key}</h1><p>{types} · {reference}</p></header><div class="arms">'
        + "".join(card(root, row, a) for a in ARMS)
        + "</div>"
        + f'<div class="proofline">{reference_images}<div><b>{tr('入口', 'Entrance')}</b> {location["lat"]:.7f}, {location["lng"]:.7f}'
        f"<br>{safe(gate_info)}<br>{tr('Google Street View · 2025 年 3 月', 'Google Street View · March 2025')}</div></div></section>"
    )
    write_report(root / "report" / "houses" / f"{key}.html", layout(key, "../style.css", body),
                 "../survey-report-language.js")


def scores_table(metrics):
    parts = []
    for name, scope in metrics.items():
        count = scope["known"]
        a, b = (scope["groups"][arm]["correct"] for arm in ARMS)
        parts.append(
            f"<tr><th>{name}</th><td>{scope['gates']}</td><td>{count}</td><td>{a} / {count}</td><td>{b} / {count}</td></tr>"
        )
    return (
        f"<table><thead><tr><th>{tr('街道', 'Street')}</th><th>{tr('入口', 'Entrance')}</th><th>{tr('有答案', 'Reference available')}</th><th>{tr('A 正确', 'A correct')}</th><th>{tr('B 正确', 'B correct')}</th></tr></thead><tbody>"
        + "".join(parts)
        + "</tbody></table>"
    )


def result_table(rows):
    table_rows = []
    for r in rows:
        key = r["id"]
        ref = safe(r["truth"]["plate"] or tr('未核实', 'Unverified'))
        kind = r["differenceKind"] or "same"
        table_rows.append(
            f'<tr data-kind="{kind}" data-street="{r["street"]}"><th><a href="report/houses/{key}.html">{key}</a></th>'
            f"<td>{ref}</td><td>{display(r['arms']['A'])}</td><td>{display(r['arms']['B'])}</td>"
            f"<td>{len(r['arms']['A']['shots'])} / {len(r['arms']['B']['shots'])}</td></tr>"
        )
    return (
        f'<div class="scroll"><table id="gate-table"><thead><tr><th>{tr('入口编号', 'Entrance ID')}</th><th>{tr('封存答案', 'Sealed reference')}</th><th>{tr('组 A', 'Group A')}</th><th>{tr('组 B', 'Group B')}</th>'
        f"<th>{tr('取景张数 A / B', 'Photos A / B')}</th></tr></thead><tbody>" + "".join(table_rows) + "</tbody></table></div>"
    )


def report(root):
    data = load(root / "results.json")
    copyfile(Path(__file__).with_name("house_survey_blind_report.css"), root / "report" / "style.css")
    write_language_script(root / "report")
    for locale in ("en", "zh-Hans"):
        with in_language(locale):
            render_report(root, data)
    export_tables(root, data["rows"])


def render_report(root, data):
    s = data["summary"]
    rows = data["rows"]
    a, b = (s["groups"][k] for k in ARMS)
    n = s["known"]
    c = load(root / "trial" / "contract.json")
    lessons = load(root / "trial" / "lessons.json")
    shown = {tip for r in rows for tip in r["arms"]["B"].get("compositionLessons", [])}
    shown.update(tip for r in rows for shot in r["arms"]["B"]["shots"] for tip in shot["lessonIds"])
    known_rate = f"{100 * n / s['gates']:.1f}%" if s["gates"] else "0%"
    gain = 100 * (b["correct"] - a["correct"]) / n if n else None
    change = f"{gain:+.0f} {tr('个百分点', 'percentage points')}" if gain is not None else tr('暂无评分样本', 'No scorable sample')
    coverage = load(root / "trial" / "coverage.json")
    unframed = sum(r["gatesWithoutOutline"] for r in coverage.values())
    raw = sum(r["rawOutlines"] for r in coverage.values())
    excluded = Counter(d["status"] for d in load(root / "gate-audit.json")["decisions"].values())

    def metric(label, value):
        return f"<div><span>{label}</span><strong>{value}</strong></div>"

    metrics = (
        metric(tr('住宅入口', 'Residential entrances'), s["gates"])
        + metric(tr('独立答案', 'Independent references'), n)
        + metric(tr('A 组读对', 'Group A correct'), a["correct"])
        + metric(tr('B 组读对', 'Group B correct'), b["correct"])
    )
    method = tr(
        "A 使用原有拍法。B 从第 3 路的 {0} 条历史经验中，按拍摄部位用到了 {1} 条。"
        "两组都用 {2}，每户最多 {3} 张预览和 {4} 张正式取景。",
        "A used the original capture method. B applied {1} of the {0} lessons from Street 3 to relevant views. "
        "Both groups used {2}, with a limit of {3} previews and {4} photos per home.",
        len(lessons), len(shown), safe(c["model"]), c["previewBudget"], c["photoBudget"],
    )
    outcomes = tr(
        "在可评分入口中，B 相对 A 为 <strong>{0}</strong>。仅 A 读对 {1} 户，仅 B 读对 {2} 户。"
        "独立照片能确认答案的入口占 {3}。配对精确检验 p = {4:.3f}。",
        "Among scorable entrances, B’s accuracy difference from A was <strong>{0}</strong>. "
        "A alone correctly identified {1} homes, and B alone identified {2}. "
        "Independent images provided a reference for {3} of entrances. Paired exact test p = {4:.3f}.",
        change, len(s["aOnly"]), len(s["bOnly"]), known_rate, s["twoSidedExactP"],
    )
    photo_total = tr("两组实际用了 {} / {} 张正式取景。", "Photos taken by A / B: {} / {}.", a["photos"], b["photos"])
    title = tr("第 12、13 路门牌盲测", "Blind house-number trial on Streets 12 and 13")
    result = (
        f'<div class="intro"><header><p class="eyebrow">Alamat / Google Street View</p><h1>{title}</h1>'
        f'<p>{tr("Jalan Desa Temiang · 芙蓉 · 影像摄于 2025 年 3 月", "Jalan Desa Temiang · Seremban · imagery from March 2025")}</p>'
        f'</header><div class="metrics">{metrics}</div><h2>{tr("同一批入口，两种拍法", "The same entrances, two capture methods")}</h2><p>{method}</p>'
        + scores_table({tr("第 {} 路", "Street {}", k): v for k, v in data["streets"].items()})
        + f'<p>{outcomes}</p><p>{photo_total} <a href="#results">{tr("逐户看照片 ↓", "View household photos ↓")}</a></p></div>'
    )
    table = result_table(rows)
    diff_types = "".join(f'<option value="{k}">{v}</option>' for k, v in tr(DIFFERENCE, DIFFERENCE_EN).items())
    detail_list = tr('、', ', ').join(f'<a href="report/houses/{k}.html">{k}</a>' for k in s["bOnly"]) or tr('无', 'None')
    losses = tr('、', ', ').join(f'<a href="report/houses/{k}.html">{k}</a>' for k in s["aOnly"]) or tr('无', 'None')
    filters = f"""<script>const gateRows=[...document.querySelectorAll('#gate-table tbody tr')];
       function draw(){{const k=document.querySelector('#kind').value, s=document.querySelector('#street').value;
       let visible=0;for(const tr of gateRows){{tr.hidden=!!((s&&tr.dataset.street!==s)||
       (k==='different'?tr.dataset.kind==='same':k&&tr.dataset.kind!==k)); if(!tr.hidden)visible++}}
       document.querySelector('#visible').textContent=visible+' {tr('户', 'homes')}';}}
       document.querySelectorAll('select').forEach(el=>el.addEventListener('change',draw));draw();</script>"""
    audit_note = ""
    earlier = root / "first-pass" / "results.json"
    if earlier.is_file():
        prior = load(earlier)["summary"]
        audit_note = "<p>" + tr(
            "首轮 A 读对 {0}/{2}，B 读对 {1}/{2}。复查发现测评程序会跳过小于 10° 的变焦请求，"
            "本轮给两组接上正式相机的变焦限制，沿用封存的入口、答案和拍摄预算。",
            "In the first pass, A correctly read {0}/{2} and B read {1}/{2}. "
            "The evaluation skipped zoom requests below 10°. This run applied the production camera’s zoom limit "
            "to both groups, keeping the sealed entrances, references and capture budgets.",
            prior["groups"]["A"]["correct"], prior["groups"]["B"]["correct"], prior["known"],
        ) + f' <a href="first-pass/report.html">{tr("查看首轮原始报告", "View the original first-pass report")}</a></p>'
    grade_note = "<p>" + tr(
        "在有封存答案的入口，A 有 {0} 户读错文字，{1} 户读到邻户；B 分别为 {2} 户和 {3} 户。推测号不参加实拍评分。",
        "Among entrances with sealed references, A had {0} incorrect transcriptions and {1} readings from neighbouring homes. "
        "B had {2} and {3}, respectively. Inferred numbers are excluded from photographic scores.",
        a["knownStatus"].get("wrong_text", 0), a["knownStatus"].get("wrong_house", 0),
        b["knownStatus"].get("wrong_text", 0), b["knownStatus"].get("wrong_house", 0),
    ) + "</p>"
    coverage_note = tr(
        "卫星自动分户给出 {0} 个候选框。{1} 个街景入口未匹配到自动框，两组都用同一个已定位的院门取景。"
        "街景清点排除了 {2} 个重复入口和 {3} 个非住宅，另外 {4} 处边界未能确定。"
        "独立参照无法判明的 {5} 户保留照片及未读原因。地图点位是街景估算的院门位置。",
        "Automatic satellite subdivision yielded {0} candidate outlines. {1} Street View entrances had no matching "
        "outline. Both groups used the same located gate for each. The audit excluded {2} duplicate entrances "
        "and {3} non-residential sites; {4} boundaries remain unresolved. Photos and unread reasons are available "
        "for the {5} homes without an independent reference. Map pins mark gate positions estimated from Street View.",
        raw, unframed, excluded["duplicate"], excluded["not_house"], excluded["uncertain"], s["unknown"],
    )
    more = (
        f'<section id="results"><h2>{tr('逐户证据', 'Household evidence')}</h2><p>{tr('仅 B 读对', 'Only B correct')}　{detail_list}<br>{tr('仅 A 读对', 'Only A correct')}　{losses}</p>'
        f"<p>{coverage_note}</p>"
        + grade_note
        + audit_note
        + f'<p><a href="report/differences.html">{tr('查看', 'View')} {len(data["different"])} {tr('户差异截图', 'household comparison screenshots')}</a> · '
        f'<a href="report/scores.csv">{tr('逐户 CSV', 'Household CSV')}</a> · <a href="report/blind-trial.sqlite3">{tr('调查数据库', 'Survey database')}</a></p>'
        f'<div class="controls"><label>{tr('街道', 'Street')} <select id="street"><option value="">{tr('两条路', 'Both streets')}</option><option>12</option><option>13</option></select></label>'
        f'<label>{tr('结果', 'Result')} <select id="kind"><option value="">{tr('全部', 'All')}</option><option value="different">{tr('仅差异户', 'Differences only')}</option>{diff_types}'
        f'<option value="same">{tr('结论一致', 'Matching findings')}</option></select></label><output id="visible"></output></div>{table}</section>{filters}'
    )
    write_report(
        root / "report.html",
        layout(
            tr('第 12、13 路门牌盲测', 'Blind house-number trial on Streets 12 and 13'),
            "report/style.css",
            '<section id="overview"><div class="atlas">'
            + mapped(root, rows)
            + "</div>"
            + result
            + "</section>"
            + more,
        ),
        "report/survey-report-language.js",
    )
    differences = []
    for row in rows:
        house_page(root, row)
        if row["different"]:
            key = row["id"]
            differences.append(
                f'<article><h3><a href="houses/{key}.html">{key}</a> <small>{tr(DIFFERENCE, DIFFERENCE_EN)[row["differenceKind"]]}</small></h3>'
                f'<a href="screenshots/{key}.png"><img loading="lazy" class="diffshot" src="screenshots/{key}.png" '
                f'alt="{key} {tr('两组取景与门牌对照', 'comparison of views and house-number readings')}"></a></article>'
            )
    gallery = f'<nav><a href="../report.html">{tr('返回地图', 'Back to map')}</a></nav><h1>{tr('逐户差异截图', 'Household comparison screenshots')}</h1>' + "".join(differences)
    write_report(root / "report" / "differences.html", layout(tr('逐户差异截图', 'Household comparison screenshots'), "style.css", gallery),
                 "survey-report-language.js")


def export_tables(root, rows):
    path = root / "report"
    with (path / "scores.csv").open("w", encoding="utf-8-sig", newline="") as f:
        out = csv.writer(f)
        out.writerow(
            [
                "gate",
                "street",
                "side",
                "lat",
                "lng",
                "reference",
                "A_read",
                "A_grade",
                "A_photos",
                "B_read",
                "B_grade",
                "B_photos",
                "difference",
            ]
        )
        for r in rows:
            vals = [
                v
                for arm in ARMS
                for v in (r["arms"][arm]["plate"], r["arms"][arm]["status"], len(r["arms"][arm]["shots"]))
            ]
            out.writerow(
                [
                    r["id"],
                    r["street"],
                    r["side"],
                    r["point"]["lat"],
                    r["point"]["lng"],
                    r["truth"]["plate"],
                    *vals,
                    r["differenceKind"],
                ]
            )
    building = path / "blind-trial.building"
    with closing(sqlite3.connect(building)) as db, db:
        db.executescript("""PRAGMA foreign_keys=ON;
        CREATE TABLE IF NOT EXISTS gates(id TEXT PRIMARY KEY, street TEXT, side TEXT, gate_lat REAL, gate_lng REAL,
            reference_plate TEXT, reference_image TEXT, reference_crop TEXT);
        CREATE TABLE IF NOT EXISTS readings(gate TEXT REFERENCES gates(id), arm TEXT, plate TEXT, grade TEXT, reason TEXT,
            previews INTEGER, evidence_crop TEXT, PRIMARY KEY(gate,arm));
        CREATE TABLE IF NOT EXISTS building_candidates(id TEXT PRIMARY KEY, street TEXT, geometry_geojson TEXT);
        CREATE TABLE IF NOT EXISTS gate_candidates(gate TEXT REFERENCES gates(id), candidate TEXT REFERENCES building_candidates(id),
            PRIMARY KEY(gate,candidate));
        CREATE TABLE IF NOT EXISTS photos(gate TEXT,arm TEXT,ordinal INTEGER,pano TEXT,heading REAL,pitch REAL,fov REAL,
            image TEXT,source TEXT,reason TEXT,PRIMARY KEY(gate,arm,ordinal), FOREIGN KEY(gate,arm) REFERENCES readings(gate,arm));""")
        db.execute("DELETE FROM photos")
        db.execute("DELETE FROM readings")
        db.execute("DELETE FROM gate_candidates")
        db.execute("DELETE FROM building_candidates")
        db.execute("DELETE FROM gates")
        for street in sorted({r["street"] for r in rows}):
            homes = load(root / "outlines" / f"J{street}.json")["homes"]
            for index, home in enumerate(homes, 1):
                db.execute(
                    "INSERT INTO building_candidates VALUES(?,?,?)",
                    (f"J{street}-roof-{index:03d}", street, json.dumps(home["geometry"])),
                )
        for r in rows:
            key, ref = r["id"], r["truth"]
            db.execute(
                "INSERT INTO gates VALUES(?,?,?,?,?,?,?,?)",
                (
                    key,
                    r["street"],
                    r["side"],
                    r["point"]["lat"],
                    r["point"]["lng"],
                    ref["plate"],
                    ref.get("context"),
                    ref.get("crop") if ref["plate"] else None,
                ),
            )
            db.executemany(
                "INSERT INTO gate_candidates VALUES(?,?)", [(key, candidate) for candidate in r["outlines"]]
            )
            for arm in ARMS:
                v = r["arms"][arm]
                db.execute(
                    "INSERT INTO readings VALUES(?,?,?,?,?,?,?)",
                    (key, arm, v["plate"], v["status"], v["reason"], v["previews"], v["crop"]),
                )
                for i, s in enumerate(v["shots"], 1):
                    pose = s["pose"]
                    db.execute(
                        "INSERT INTO photos VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (
                            key,
                            arm,
                            i,
                            pose["pano"],
                            pose["heading"],
                            pose["pitch"],
                            pose["fov"],
                            s["file"],
                            s["source"],
                            s["reason"],
                        ),
                    )
    building.replace(path / "blind-trial.sqlite3")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("work", type=Path)
    report(p.parse_args().work)
