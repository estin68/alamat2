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
DIFFERENCE = {
    "score": "准确率有差异",
    "reading": "读数或归属有差异",
    "spelling": "牌面写法有差异",
    "unread_reason": "两组未读原因不同",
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
LABEL = {"A": "原有拍法", "B": "加入第 3 路经验"}


def safe(value):
    return escape(str(value), quote=True)


def write(path, text):
    atomic_bytes(path, text.encode())


def layout(title, css, body):
    return f"""<!doctype html><html lang="zh-Hans"><head><meta charset="utf-8"><meta name="viewport"
        content="width=device-width,initial-scale=1"><title>{safe(title)}</title><link rel="stylesheet"
        href="{css}"></head><body><main>{body}</main></body></html>"""


def display(r):
    status = safe(STATUS[r["status"]])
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
        label = f"{key}，{SHADES[tone(r)]}" + (f"，门牌 {verified}" if verified else "")
        plaque = f'<span class="plaque side-{r["side"]}">{safe(verified)}</span>' if verified else ""
        dots.append(
            f'<a class="pin {tone(r)}" href="report/houses/{key}.html" title="{safe(label)}" '
            f'aria-label="{safe(label)}" style="left:{x:.3f}%;top:{y:.3f}%">{plaque}</a>'
        )
    legend = "".join(f'<span><i class="{t}"></i>{s}</span>' for t, s in SHADES.items())
    return (
        '<div class="map"><img src="report/google-map.png" alt="Google Maps 卫星图，标出两条路的入口">'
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
        return shots[reading["confirmedShot"] - 1], reading["crop"], "相机读到的固定牌面"
    for index, shot in reversed(list(enumerate(shots, 1))):
        crop = root / "trial" / "arms" / reading["arm"] / reading["id"] / f"crop-{index}.png"
        if crop.is_file():
            return shot, str(crop.relative_to(root)), "两次读数有分歧的裁切"
    marked = [shot for shot in shots if shot["box"]]
    if marked:
        best = min(marked, key=lambda shot: (shot["pose"]["fov"], shot["source"] != "native"))
        output = root / "report" / "candidate-crops" / f"{reading['id']}-{reading['arm']}.png"
        with open_frame((root / best["file"]).read_bytes(), native=True) as frame:
            crop, _ = focused_pixels(frame, best["box"], padding=0.8)
        with crop, BytesIO() as buffer:
            crop.save(buffer, "PNG")
            atomic_bytes(output, buffer.getvalue())
        return best, str(output.relative_to(root)), "相机定位的疑似牌面，尚未核实"
    if len(shots) > 1:
        best = min(shots[1:], key=lambda shot: shot["pose"]["fov"])
        return best, best["file"], "最近的细节取景"
    return shots[0] if shots else None, None, "无可核实的门牌特写"


def card(root, row, arm):
    r = row["arms"][arm]
    shots = r["shots"]
    best, detail, detail_label = detail_evidence(root, r)
    front = shots[0]["file"] if shots else r.get("overview")
    reason = REASON.get(r["reason"], r["reason"])
    photos = image(front, "首次门面取景") + image(
        detail, detail_label if detail else "无可核实的门牌特写", cls="detail" if r["crop"] else ""
    )
    link = f'<a href="{safe(street_url(best))}">在 Google 街景看此角度 ↗</a>' if best else ""
    steps = "".join(
        image(s["file"], f"第 {i} 张 · {s['pose']['fov']:.0f}° · {REASON.get(s['reason'], s['reason'])}")
        for i, s in enumerate(shots, 1)
    )
    return (
        f'<article class="arm"><h3>组 {arm} <small>{LABEL[arm]}</small></h3>'
        f'<div class="reading">{display(r)}</div><p class="why">{safe(reason)}</p><div class="photos">{photos}</div>'
        f"<footer>{len(shots)} 张取景 · {r['previews']} 张预览 {link}</footer>"
        f'<details><summary>查看全部原图</summary><div class="steps">{steps}</div></details></article>'
    )


def house_page(root, row):
    key = row["id"]
    truth = row["truth"]
    reference = (
        f"独立复核门牌 <strong>{safe(truth['plate'])}</strong>"
        if truth["plate"]
        else "独立参照未能核实完整门牌"
    )
    types = DIFFERENCE.get(row["differenceKind"], "两组结论一致")
    gate_info = "、".join(row["outlines"]) or "卫星自动分户未匹配到此入口"
    location = row["point"]
    reference_images = (
        image(truth.get("crop") if truth["plate"] else None, "封存的门牌裁切", cls="proof")
        if truth["plate"]
        else ""
    )
    link = '<a href="../../report.html#results">返回两条路的结果</a>'
    body = (
        f'<nav>{link}</nav><section id="comparison"><header><p class="eyebrow">Jalan Desa Temiang {row["street"]}</p>'
        f'<h1>{key}</h1><p>{types} · {reference}</p></header><div class="arms">'
        + "".join(card(root, row, a) for a in ARMS)
        + "</div>"
        + f'<div class="proofline">{reference_images}<div><b>入口</b> {location["lat"]:.7f}, {location["lng"]:.7f}'
        f"<br>{safe(gate_info)}<br>Google Street View · 2025 年 3 月</div></div></section>"
    )
    write(root / "report" / "houses" / f"{key}.html", layout(key, "../style.css", body))


def scores_table(metrics):
    parts = []
    for name, scope in metrics.items():
        count = scope["known"]
        a, b = (scope["groups"][arm]["correct"] for arm in ARMS)
        parts.append(
            f"<tr><th>{name}</th><td>{scope['gates']}</td><td>{count}</td><td>{a} / {count}</td><td>{b} / {count}</td></tr>"
        )
    return (
        "<table><thead><tr><th>街道</th><th>入口</th><th>有答案</th><th>A 正确</th><th>B 正确</th></tr></thead><tbody>"
        + "".join(parts)
        + "</tbody></table>"
    )


def result_table(rows):
    tr = []
    for r in rows:
        key = r["id"]
        ref = safe(r["truth"]["plate"] or "未核实")
        kind = r["differenceKind"] or "same"
        tr.append(
            f'<tr data-kind="{kind}" data-street="{r["street"]}"><th><a href="report/houses/{key}.html">{key}</a></th>'
            f"<td>{ref}</td><td>{display(r['arms']['A'])}</td><td>{display(r['arms']['B'])}</td>"
            f"<td>{len(r['arms']['A']['shots'])} / {len(r['arms']['B']['shots'])}</td></tr>"
        )
    return (
        '<div class="scroll"><table id="gate-table"><thead><tr><th>入口编号</th><th>封存答案</th><th>组 A</th><th>组 B</th>'
        "<th>取景张数 A / B</th></tr></thead><tbody>" + "".join(tr) + "</tbody></table></div>"
    )


def report(root):
    data = load(root / "results.json")
    copyfile(Path(__file__).with_name("house_survey_blind_report.css"), root / "report" / "style.css")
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
    change = f"{gain:+.0f} 个百分点" if gain is not None else "暂无评分样本"
    coverage = load(root / "trial" / "coverage.json")
    unframed = sum(r["gatesWithoutOutline"] for r in coverage.values())
    raw = sum(r["rawOutlines"] for r in coverage.values())
    excluded = Counter(d["status"] for d in load(root / "gate-audit.json")["decisions"].values())

    def metric(label, value):
        return f"<div><span>{label}</span><strong>{value}</strong></div>"

    metrics = (
        metric("住宅入口", s["gates"])
        + metric("独立答案", n)
        + metric("A 组读对", a["correct"])
        + metric("B 组读对", b["correct"])
    )
    result = (
        f'<div class="intro"><header><p class="eyebrow">Alamat / Google Street View</p><h1>第 12、13 路门牌盲测</h1>'
        f'<p>Jalan Desa Temiang · 芙蓉 · 影像摄于 2025 年 3 月</p></header><div class="metrics">{metrics}</div>'
        f"<h2>同一批入口，两种拍法</h2><p>A 使用原有拍法。B 从第 3 路的 {len(lessons)} 条历史经验中，按拍摄部位用到了 {len(shown)} 条。"
        f"两组都用 {safe(c['model'])}，每户最多 {c['previewBudget']} 张预览和 {c['photoBudget']} 张正式取景。</p>"
        + scores_table({f"第 {k} 路": v for k, v in data["streets"].items()})
        + f"<p>在可评分入口中，B 相对 A 为 <strong>{change}</strong>。仅 A 读对 {len(s['aOnly'])} 户，仅 B 读对 {len(s['bOnly'])} 户。"
        f"独立照片能确认答案的入口占 {known_rate}。配对精确检验 p = {s['twoSidedExactP']:.3f}。</p>"
        + f"<p>两组实际用了 {a['photos']} / {b['photos']} 张正式取景。"
        f'<a href="#results">逐户看照片 ↓</a></p></div>'
    )
    table = result_table(rows)
    diff_types = "".join(f'<option value="{k}">{v}</option>' for k, v in DIFFERENCE.items())
    detail_list = "、".join(f'<a href="report/houses/{k}.html">{k}</a>' for k in s["bOnly"]) or "无"
    losses = "、".join(f'<a href="report/houses/{k}.html">{k}</a>' for k in s["aOnly"]) or "无"
    filters = """<script>const gateRows=[...document.querySelectorAll('#gate-table tbody tr')];
       function draw(){const k=document.querySelector('#kind').value, s=document.querySelector('#street').value;
       let visible=0;for(const tr of gateRows){tr.hidden=!!((s&&tr.dataset.street!==s)||
       (k==='different'?tr.dataset.kind==='same':k&&tr.dataset.kind!==k)); if(!tr.hidden)visible++}
       document.querySelector('#visible').textContent=visible+' 户';}
       document.querySelectorAll('select').forEach(el=>el.addEventListener('change',draw));draw();</script>"""
    audit_note = ""
    earlier = root / "first-pass" / "results.json"
    if earlier.is_file():
        prior = load(earlier)["summary"]
        audit_note = (
            f"<p>首轮 A 读对 {prior['groups']['A']['correct']}/{prior['known']}，B 读对 "
            f"{prior['groups']['B']['correct']}/{prior['known']}。复查发现测评程序会跳过小于 10° 的变焦请求，"
            "本轮给两组接上正式相机的变焦限制，沿用封存的入口、答案和拍摄预算。"
            '<a href="first-pass/report.html">查看首轮原始报告</a></p>'
        )
    grade_note = (
        f"<p>在有封存答案的入口，A 有 {a['knownStatus'].get('wrong_text', 0)} 户读错文字，"
        f"{a['knownStatus'].get('wrong_house', 0)} 户读到邻户；B 分别为 {b['knownStatus'].get('wrong_text', 0)} 户和 "
        f"{b['knownStatus'].get('wrong_house', 0)} 户。推测号不参加实拍评分。</p>"
    )
    more = (
        f'<section id="results"><h2>逐户证据</h2><p>仅 B 读对　{detail_list}<br>仅 A 读对　{losses}</p>'
        f"<p>卫星自动分户给出 {raw} 个候选框。{unframed} 个街景入口未匹配到自动框，两组都用同一个已定位的院门取景。"
        f"街景清点排除了 {excluded['duplicate']} 个重复入口和 {excluded['not_house']} 个非住宅，另外 {excluded['uncertain']} 处边界未能确定。"
        f"独立参照无法判明的 {s['unknown']} 户保留照片及未读原因。地图点位是街景估算的院门位置。</p>"
        + grade_note
        + audit_note
        + f'<p><a href="report/differences.html">查看 {len(data["different"])} 户差异截图</a> · '
        '<a href="report/scores.csv">逐户 CSV</a> · <a href="report/blind-trial.sqlite3">调查数据库</a></p>'
        f'<div class="controls"><label>街道 <select id="street"><option value="">两条路</option><option>12</option><option>13</option></select></label>'
        f'<label>结果 <select id="kind"><option value="">全部</option><option value="different">仅差异户</option>{diff_types}'
        f'<option value="same">结论一致</option></select></label><output id="visible"></output></div>{table}</section>{filters}'
    )
    write(
        root / "report.html",
        layout(
            "第 12、13 路门牌盲测",
            "report/style.css",
            '<section id="overview"><div class="atlas">'
            + mapped(root, rows)
            + "</div>"
            + result
            + "</section>"
            + more,
        ),
    )
    differences = []
    for row in rows:
        house_page(root, row)
        if row["different"]:
            key = row["id"]
            differences.append(
                f'<article><h3><a href="houses/{key}.html">{key}</a> <small>{DIFFERENCE[row["differenceKind"]]}</small></h3>'
                f'<a href="screenshots/{key}.png"><img loading="lazy" class="diffshot" src="screenshots/{key}.png" '
                f'alt="{key} 两组取景与门牌对照"></a></article>'
            )
    gallery = '<nav><a href="../report.html">返回地图</a></nav><h1>逐户差异截图</h1>' + "".join(differences)
    write(root / "report" / "differences.html", layout("逐户差异截图", "style.css", gallery))
    export_tables(root, rows)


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
