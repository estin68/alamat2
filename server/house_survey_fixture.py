"""An offline street with synthetic parcels, viewpoints, and read outcomes."""

import json
from io import BytesIO
from math import atan2, cos, degrees, radians

from PIL import Image, ImageDraw, ImageFont
from PIL.PngImagePlugin import PngInfo
from shapely.geometry import box, mapping

from street_view_geometry import SIZE, ray_pixel


ORIGIN = (101.923, 2.749)
EAST_SCALE = 111_320 * cos(radians(ORIGIN[1]))
SOURCE = "Alamat simulated neighborhood"


def point(x, y):
    return ORIGIN[0] + x / EAST_SCALE, ORIGIN[1] + y / 111_320


def coords(x, y):
    lng, lat = point(x, y)
    return {"lng": lng, "lat": lat}


def rectangle(left, bottom, right, top):
    x0, y0 = point(left, bottom)
    x1, y1 = point(right, top)
    return mapping(box(x0, y0, x1, y1))


ROAD = [point(-15, 0), point(85, 0)]
AREA = rectangle(-5, 4, 72, 26)
VIEW = (*point(-12, -26), *point(80, 43))
SCENES = (
    (0, "12A", "first", "#d8b686"),
    (9, "14/J3", "gate", "#bfb6a3"),
    (18, "16B", "detail", "#b3bec2"),
    (27, "18", "neighbor", "#c7ab96"),
    (36, None, "no_view", "#c6bda4"),
    (45, None, "blocked", "#e0c6a3"),
    (56, "26", "first", "#b9c0a6"),
    (65, None, "bare", "#d7ba9a"),
)


def outline(index, x):
    return {"id": f"{index:032x}", "geometry": rectangle(x - 4.5, 6, x + 4.5, 24), "anchor": coords(x, 18),
            "frontage": [point(x - 4.5, 6), point(x + 4.5, 6)], "facade": [point(x - 3.9, 16), point(x + 3.9, 16)],
            "road": ROAD, "street": "Jalan Simulasi 3"}


def preview():
    homes = [{"geometry": outline(i, x)["geometry"], "roof": rectangle(x - 4.3, 15.8, x + 4.3, 23.8), "color": color}
             for i, (x, _, _, color) in enumerate(SCENES, 1)]
    return {"selection": AREA, "bounds": VIEW, "road": ROAD, "homes": homes, "start": coords(-5, 5)}


def projected_box(pose, x, y, width, bottom, height):
    camera = pose["point"]
    cam_x, cam_y = (camera["lng"] - ORIGIN[0]) * EAST_SCALE, (camera["lat"] - ORIGIN[1]) * 111_320
    points = []
    for dx in (-width / 2, width / 2):
        east, north = x + dx - cam_x, y - cam_y
        direction = degrees(atan2(east, north))
        distance = (east**2 + north**2)**.5
        for altitude in (bottom, bottom + height):
            p = ray_pixel(pose, direction, degrees(atan2(altitude - 2.1, distance)))
            if p:
                points.append(p)
    if len(points) != 4:
        return None
    xs, ys = zip(*points, strict=True)
    bounds = [round(min(xs)), round(min(ys)), round(max(xs)), round(max(ys))]
    return bounds if bounds[0] < SIZE and bounds[2] > 0 and bounds[1] < SIZE and bounds[3] > 0 else None


def normalize_box(box):
    return [round(max(0, min(SIZE, n)) * 1000 / SIZE) for n in box] if box else None


def draw_house(draw, pose, x, color, case):
    def block(x, y, w, bottom, height, fill, outline=None):
        bounds = projected_box(pose, x, y, w, bottom, height)
        if bounds:
            draw.rectangle(bounds, fill, outline, 2)
        return bounds

    block(x, 15.95, 8.6, 0, 5.5, color, "#69564d")
    block(x, 15.9, 9, 5.2, .8, "#604b45")
    block(x - 2.35, 15.85, 1.8, 2.65, 1.35, "#4c6465", "#eee5d0")
    block(x + 2.0, 15.85, 1.8, 1.35, 1.65, "#536e6d", "#eee5d0")
    door = block(x, 15.75, 1.65, 0, 2.35, "#4d433b", "#f0e0c6")
    gate = None
    if case != "bare":
        for offset in (-3.5, 3.5):
            block(x + offset, 6.1, .52, 0, 1.65, "#c29d7f", "#82624f")
        gate = block(x, 6, 6.6, .06, 1.04, "#3a4c47", "#222f2a")
        for offset in range(-3, 4):
            block(x + offset * .86, 5.98, .08, .1, .97, "#8e9c86")
    if case == "blocked":
        canopy = projected_box(pose, x - .25, 5.7, 7.9, .75, 4.2)
        if canopy:
            draw.ellipse(canopy, "#4d6341", "#324e36", 3)
        door = None
    return normalize_box(gate), normalize_box(door)


class FixtureSurvey:
    def __init__(self, dispatch):
        self.dispatch = dispatch

    def partition(self, area):
        return [None]

    def outlines(self, tile):
        self.dispatch("partition")
        return [*(outline(i, scene[0]) for i, scene in enumerate(SCENES[:6], 1)),
                {"id": "f" * 32, "geometry": rectangle(51.5, 6, 69.5, 24), "road": ROAD,
                 "facade": [point(51.5, 16), point(69.5, 16)], "issue": "unresolved_row"}]

    def metadata(self, where):
        self.dispatch("metadata")
        x = (where["lng"] - ORIGIN[0]) * EAST_SCALE
        index = min(range(len(SCENES)), key=lambda n: abs(SCENES[n][0] - x))
        if SCENES[index][2] == "no_view" or 29.5 <= x <= 42.5:
            return None
        station = round(x, 1)
        return {"pano": f"simulated-{station}", "point": coords(station, -1.8), "date": None, "credit": SOURCE}

    def frame(self, pose):
        self.dispatch("photo")
        x = (pose["aim"]["lng"] - ORIGIN[0]) * EAST_SCALE
        target = min(range(len(SCENES)), key=lambda n: abs(SCENES[n][0] - x))
        with Image.new("RGB", (SIZE, SIZE), "#a6bdc4") as photo:
            draw = ImageDraw.Draw(photo)
            draw.rectangle((0, 330, SIZE, SIZE), "#939190")
            draw.rectangle((0, 420, SIZE, 484), "#c0b398")
            openings = None
            for i, (center, _, case, color) in enumerate(SCENES):
                gate, door = draw_house(draw, pose, center, color, case)
                if i == target:
                    openings = {"gate": gate, "door": door, "gateFree": case == "bare", "targetVisible": bool(gate or door)}
            center, literal, case, _ = SCENES[target]
            gate_sign = case in ("gate", "detail", "neighbor")
            marker = projected_box(pose, center + (5.2 if case == "neighbor" else 1.55),
                                   5.98 if gate_sign else 15.72, .76, 1.26, .34)
            result = {"state": "not_visible", "box": None, "literal": None, "surface": "gate" if gate_sign else "door"}
            role = pose["role"]
            visible = case in ("first", "neighbor") or (gate_sign and role != "door")
            if case == "blocked":
                result["state"] = "occluded"
            if literal and marker and visible:
                value = literal if case != "detail" or role == "detail" else None
                draw.rectangle(marker, "#f3e4c5", "#564940", 1)
                if value:
                    draw.text(((marker[0] + marker[2]) / 2, (marker[1] + marker[3]) / 2), value, "#303637",
                              font=ImageFont.load_default(size=max(9, min(32, marker[3] - marker[1] - 1))), anchor="mm")
                result.update(state="visible" if value else "unreadable", literal=value, agrees=bool(value),
                              box=normalize_box(marker))
            draw.rectangle((0, SIZE - 31, SIZE, SIZE), "#253840")
            draw.text((14, SIZE - 24), "ALAMAT  /  SYNTHETIC STREET", "#e1e6dd", font=ImageFont.load_default(size=14))
            meta = PngInfo()
            meta.add_text("openings", json.dumps(openings))
            meta.add_text("read", json.dumps(result))
            file = BytesIO()
            photo.save(file, format="PNG", pnginfo=meta)
        return "png", file.getvalue()

    def openings(self, raw, context):
        self.dispatch("geometry")
        with Image.open(BytesIO(raw)) as photo:
            return json.loads(photo.info["openings"])

    def read(self, raw, context):
        self.dispatch("plate")
        with Image.open(BytesIO(raw)) as photo:
            return json.loads(photo.info["read"])
