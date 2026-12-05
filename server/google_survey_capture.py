"""Google Street View acquisition for a bounded, two-sided survey. Images live in memory."""
import hashlib
import json
import math
import os
from collections import OrderedDict
from io import BytesIO
from threading import Lock
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from PIL import Image
from shapely import transform
from shapely.geometry import LineString, MultiLineString, Point, shape

from facade_index import preview, project_road
from facade_transcription import (BOX_SCHEMA, FOCUSED_SCHEMA, MODEL, localized_box, overlaps, read_focused_plate,
                                  read_frontage, valid_opening, valid_text)
from house_number_vision import ask_vision, image_input, object_schema
from google_access import google_paused
from local_house_ocr import ROAD_PLATE, parse_street_plate
from street_survey import angular_gap, azimuth, inventory, projected

from street_view_geometry import SIZE, image_ray, make_pose, pose_id, ray_pixel
STATIC_URL = "https://maps.googleapis.com/maps/api/streetview"
OWNERSHIP = object_schema({"gate": {"anyOf": [BOX_SCHEMA, {"type": "null"}]}})
EVIDENCE_PREVIEWS = OrderedDict()
EVIDENCE_LOCK = Lock()


class SurveyPause(Exception):
    """Stop dispatch before another paid request. The job retains its checkpoint."""


def evidence_preview(client, ref):
    key = (ref["digest"], tuple(ref["bounds"]))
    with EVIDENCE_LOCK:
        if key in EVIDENCE_PREVIEWS:
            EVIDENCE_PREVIEWS.move_to_end(key)
            return EVIDENCE_PREVIEWS[key]
    frame = client.image(ref["pose"])
    if not frame or frame[1] != ref["digest"]:
        return None
    return remember_evidence_preview(frame, ref["bounds"])


def remember_evidence_preview(frame, bounds):
    """Keep the displayed pixels of a recent capture available for exact-frame feedback."""
    key = (frame[1], tuple(bounds))
    images = preview(frame[0], bounds)
    with EVIDENCE_LOCK:
        EVIDENCE_PREVIEWS[key] = images
        if len(EVIDENCE_PREVIEWS) > 48:
            EVIDENCE_PREVIEWS.popitem(last=False)
    return images


def google_key():
    if google_paused():
        return ""
    return (os.environ.get("GOOGLE_STREET_VIEW_API_KEY") or os.environ.get("VITE_GOOGLE_MAPS_API_KEY") or "").strip()


def google_ready():
    return bool(os.environ.get("ALAMAT_DEMO_STREET_VISION") == "1" and google_key() and os.environ.get("OPENAI_API_KEY", "").strip())


def shifted(point, heading, distance):
    angle = math.radians(heading)
    return Point(point.x + math.sin(angle) * distance, point.y + math.cos(angle) * distance)


def gate_pixels(box):
    return [n * SIZE / 1000 for n in box]


def center(box):
    return (box[0] + box[2]) / 2, (box[1] + box[3]) / 2


class StreetClient:
    def __init__(self, reserve, *, cache_size=30):
        self.reserve = reserve
        self.cache = OrderedDict()
        self.cache_size = cache_size

    def request(self, kind, params):
        if google_paused():
            raise SurveyPause("google_paused")
        base = STATIC_URL + ("/metadata" if kind == "metadata" else "")
        query = urlencode({**params, "key": google_key()})
        for attempt in range(3):
            self.reserve(kind)
            try:
                with urlopen(Request(base + "?" + query), timeout=13) as reply:
                    return reply.read(3_000_000)
            except HTTPError as exc:
                if exc.code in (401, 403):
                    raise SurveyPause("google_denied") from None
                if exc.code == 404:
                    return None
                if exc.code != 429 and exc.code < 500:
                    raise SurveyPause("google_request_error") from None
            except (OSError, URLError):
                pass
            if attempt < 2:
                sleep(.4 * (attempt + 1))
        raise SurveyPause("google_unavailable")

    def metadata(self, location, radius=12):
        raw = self.request("metadata", {"location": location, "radius": radius, "source": "outdoor"})
        if not raw:
            return None
        try:
            reply = json.loads(raw)
        except (TypeError, ValueError):
            raise SurveyPause("google_unavailable") from None
        status = reply.get("status")
        if status in ("ZERO_RESULTS", "NOT_FOUND"):
            return None
        if status != "OK":
            raise SurveyPause({"REQUEST_DENIED": "google_denied", "OVER_QUERY_LIMIT": "google_quota"}.get(status, "google_unavailable"))
        pos = reply.get("location") or {}
        if not reply.get("pano_id") or not all(isinstance(pos.get(k), (float, int)) for k in ("lng", "lat")):
            raise SurveyPause("google_unavailable")
        return {"pano": reply["pano_id"], "point": {"lng": pos["lng"], "lat": pos["lat"]},
                "date": reply.get("date"), "credit": reply.get("copyright") or "Google"}

    def cached_frame(self, pose):
        key = pose_id(pose)
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]

    def remember_photo(self, pose, digest):
        frame = self.cached_frame(pose)
        if frame and frame[1] == digest:
            remember_evidence_preview(frame, (0, 0, SIZE, SIZE))

    def image(self, pose):
        cached = self.cached_frame(pose)
        if cached:
            return cached
        key = pose_id(pose)
        raw = self.request("static", {"pano": pose["pano"], "heading": pose["heading"], "pitch": pose["pitch"],
                                     "fov": pose["fov"], "size": f"{SIZE}x{SIZE}", "return_error_code": "true"})
        if not raw:
            return None
        try:
            with Image.open(BytesIO(raw), formats=("JPEG", "PNG")) as opened:
                if opened.size != (SIZE, SIZE):
                    raise ValueError
                scene = opened.convert("RGB")
        except (OSError, ValueError):
            raise SurveyPause("google_invalid_image") from None
        self.cache[key] = (scene, hashlib.sha256(raw).hexdigest())
        if len(self.cache) > self.cache_size:
            self.cache.popitem(last=False)[1][0].close()
        return self.cache[key]


class SurveyRoad:
    def __init__(self, street):
        roads, outlines, landmarks, self.boundary, features = inventory()
        if street not in roads:
            raise KeyError(street)
        paths = [shape(entry["geometry"]) for entry in roads[street]]
        geo = MultiLineString(paths)
        roofs = [shape(e["geometry"]) for e in features if e["properties"]["kind"] == "building_outline"]
        self.road, self.project, self.coordinate, self.roofs = project_road(geo, [r.exterior.coords for r in roofs if r.distance(geo) < .0004])
        others = [shape(e["geometry"]) for name, entries in roads.items() if name != street for e in entries]
        self.neighbors = transform(MultiLineString(others), self.project, interleaved=False) if others else None
        self.junctions = []
        for line in others:
            hit = line.intersection(geo)
            self.junctions.extend(projected(p.coords[0], self.project) for p in getattr(hit, "geoms", [hit])
                                  if not p.is_empty and p.geom_type == "Point")
        self.outlines = [shape(e["geometry"]) for e in outlines[street]]
        self.landmarks = [projected(item["point"], self.project) for item in landmarks if item.get("street") == street and item.get("point")]
        self.street = street

    def point(self, pose):
        return projected(pose["point"], self.project)

    def spans(self, selection=None):
        spans = []
        for i, line in enumerate(self.road.geoms):
            limits = [(0, line.length)]
            if selection is not None:
                reach = transform(selection, self.project, interleaved=False).buffer(18)
                hit = line.intersection(reach)
                limits = [(line.project(Point(part.coords[0])), line.project(Point(part.coords[-1])))
                          for part in getattr(hit, "geoms", [hit]) if part.geom_type == "LineString" and not part.is_empty]
            for a, b in limits:
                a, b = sorted((a, b))
                count = max(1, math.ceil((b - a) / 44))
                spans.extend([i, a + (b-a)*j/count, a + (b-a)*(j+1)/count] for j in range(count) if b-a >= .05)
        return spans

    def depth(self, pose, yaw):
        origin = self.point(pose)
        ray = LineString([origin, shifted(origin, yaw, 30)])
        hits = [origin.distance(hit) for roof in self.roofs if not (hit := ray.intersection(roof.boundary)).is_empty]
        return min((max(4, d - 1) for d in hits if 4 <= d <= 23), default=9)


def restored_owner(scene, parent, mark, pose, angle, reserve, *, allow_vision=True):
    """Identify a door in the wide view only after a narrow view has produced an actual plate."""
    wide, digest = scene
    if digest != parent["digest"] or parent["pose"]["pano"] != pose["pano"]:
        return None
    xy = ray_pixel(parent["pose"], *angle)
    if not xy or not all(0 <= n < SIZE for n in xy):
        return None
    prior = parent.get("plate")
    if prior and parent.get("gate") and all(prior[i]-4 <= xy[i] <= prior[i+2]+4 for i in (0, 1)):
        return parent["gate"]
    if not allow_vision:
        return None
    with mark[0].crop(mark[1]) as detail:
        prompt = ("Identify the street-facing gate or shutter belonging to the fixed plaque at "
                  f"({round(xy[0]*1000/SIZE)}, {round(xy[1]*1000/SIZE)}) on the first image (0–1000). "
                  "The second image magnifies the plaque from this same camera. Give the full opening box on the first "
                  "image only if this physical plaque is attached to that property. Ignore neighboring gates. "
                  "If the gate is cut off or ownership is unclear return null. Do not transcribe or infer a number.")
        content = [{"type": "input_text", "text": prompt}, image_input(wide, 1200, model=MODEL), image_input(detail, 700, model=MODEL)]
    reserve("vision")
    result = ask_vision(os.environ["OPENAI_API_KEY"], MODEL, "survey_gate_owner", OWNERSHIP, content, 350)
    return result["gate"] if valid_opening(wide, result.get("gate")) else None


def read_zoomed_plate(wide, photo, pose, parent, deadline, reserve):
    """Give the reader the physical context lost by requesting a narrow field of view."""
    bounds = (0,0,SIZE,SIZE)
    key = os.environ["OPENAI_API_KEY"]
    prompt = ("Both pictures show the same camera at the same moment. The first picture shows the frontage. "
              "The second picture is an optical close-up. Transcribe ONLY a physical address inscription legible "
              "in the second picture. Preserve suffix letters, punctuation and digits. Ignore watermarks, vehicles "
              "and detached items. If ambiguous or unreadable return null. Give the inscription box in the SECOND "
              "picture and the entire street-facing gate or shutter opening belonging to it in the FIRST picture. "
              "All boxes are left, top, right, bottom scaled to 0–1000. Leave gateBox null if ownership is unclear.")
    content = [{"type":"input_text","text":prompt},image_input(wide,1200,model=MODEL),image_input(photo,1200,model=MODEL)]
    reserve("vision")
    first = ask_vision(key,MODEL,"street_zoom_plate",FOCUSED_SCHEMA,content,320,deadline=deadline)
    literal = valid_text(first.get("text"))
    box = localized_box(first,bounds)
    if not literal or not box:
        return None
    second = read_focused_plate(photo,key,deadline,lambda: reserve("vision"),box,())
    if not second or second["text"]!=literal or not overlaps(box,second["box"]):
        return None
    box = second["box"]
    projected_center = ray_pixel(parent["pose"],*image_ray(pose,*center(box)))
    if not projected_center or not all(0 <= v <= SIZE for v in projected_center):
        return None
    gate = first.get("gateBox")
    if not valid_opening(wide,gate) or (parent.get("gate") and not overlaps(parent["gate"],gate)):
        gate = None
    return {"text":literal,"box":box,"gate":gate}


def read_shot(client, action, street, reserve):
    pose = action["pose"]
    image = client.image(pose)
    if not image:
        return {"marks": [], "focus": [], "gates": [], "state": "no_image"}
    photo, digest = image
    # Work in full-frame coordinates. Cropping the frame before calibration shifts every subsequent ray.
    parent = action.get("context")
    wide = client.image(parent["pose"]) if parent else None
    calibrated = bool(wide and parent["digest"] == wide[1] and parent["pose"]["pano"] == pose["pano"])
    zoom_read = action["mode"]=="tight" and calibrated
    if zoom_read:
        mark = read_zoomed_plate(wide[0],photo,pose,parent,monotonic()+45,reserve)
        read = {"plates":[mark] if mark else [],"entrances":[],"focus":[],"complete":True}
    else:
        read = read_frontage(photo, os.environ["OPENAI_API_KEY"], monotonic()+45, lambda: reserve("vision"))
    marks = []
    for item in read["plates"]:
        try:
            number, coded = parse_street_plate(item["text"], street)
        except ValueError:
            compound = ROAD_PLATE.fullmatch(item["text"])
            if not street.startswith("osm:") or not compound:
                continue
            number, coded = compound[1], False
        if not number:
            continue
        bounds = item["box"]
        angle = image_ray(pose, *center(bounds))
        owner = item.get("gate")
        owner_pose, owner_digest = pose, digest
        if zoom_read:
            owner_pose, owner_digest = parent["pose"], wide[1]
        elif calibrated:
            contextual = restored_owner(wide, parent, (photo, bounds), pose, angle, reserve)
            if contextual:
                owner, owner_pose, owner_digest = contextual, parent["pose"], wide[1]
            elif owner and (owner[0] < 12 or owner[2] > 988):
                owner = None
        gate = None
        if owner:
            left, top, right, bottom = gate_pixels(owner)
            gate = {"pose": owner_pose, "digest": owner_digest, "box": [left, top, right, bottom],
                    "heading": image_ray(owner_pose, (left+right)/2, bottom)[0]}
        marks.append({"number": number, "literal": item["text"], "coded": coded, "angle": angle,
                      "box": list(bounds), "gate": gate, "appearance": item.get("appearance")})
    return {"marks": marks, "gates": read["entrances"], "focus": read["focus"], "digest": digest,
            "state": "inspected" if read["complete"] else "partial"}


def read_door_frame(frame, pose, street, reserve, *, closeup=None, gate_box=None):
    """Blindly read the door in the center of one frame, or enlarge one unreadable plaque."""
    photo, digest = frame
    key = os.environ["OPENAI_API_KEY"]
    deadline = monotonic() + 35
    if closeup:
        result = read_focused_plate(photo, key, deadline, reserve, closeup, (), enhance=True) or {}
        bounds = result.get("box")
        confirmed_gate = result.get("gate")
        gate_box = confirmed_gate if valid_opening(photo, confirmed_gate) and (
            not gate_box or overlaps(gate_box, confirmed_gate)
        ) else None
    else:
        prompt = (
            "Read the physical house-number plate belonging to the street-facing gate, door or shutter nearest "
            "the horizontal center of this photograph. Read its visible text literally, including letters and "
            "punctuation. Ignore vehicles, business signs, watermarks and neighboring plates. Put null in text "
            "if any character is unclear. If you see an unreadable physical plaque, return its box. Return "
            "gateBox for the full opening only if you can associate it with the plate or the centered doorway. "
            "If the opening is partly outside the frame, return a readable plaque only when it clearly belongs "
            "to the centered property and leave gateBox null. When the plate's owner is unclear, leave text and box null. "
            "Use left, top, right, bottom on a "
            "0–1000 scale for both boxes. Do not infer any number."
        )
        content = [{"type": "input_text", "text": prompt}, image_input(photo, SIZE, model=MODEL)]
        reserve()
        result = ask_vision(key, MODEL, "street_door_plate", FOCUSED_SCHEMA, content, 420, deadline=deadline)
        bounds = localized_box(result, (0, 0, SIZE, SIZE))
        gate_box = result.get("gateBox")

    marks, focus = [], []
    gate = None
    openings = [gate_box] if valid_opening(photo, gate_box) and gate_box[0] >= 5 and gate_box[2] <= 995 else []
    if openings:
        left, top, right, bottom = gate_pixels(gate_box)
        gate = {"pose": pose, "digest": digest, "box": [left, top, right, bottom],
                "heading": image_ray(pose, (left + right) / 2, bottom)[0]}
    literal = valid_text(result.get("text"))
    if bounds and literal:
        try:
            number, coded = parse_street_plate(literal, street)
        except ValueError:
            number = None
        if number:
            marks.append({"number": number, "literal": literal, "coded": coded, "angle": image_ray(pose, *center(bounds)),
                          "box": list(bounds), "gate": gate, "appearance": None})
    elif bounds and not closeup:
        focus.append({"box": list(bounds), "gate": openings[0] if openings else None, "reason": "unreadable"})
    return {"marks": marks, "gates": openings, "focus": focus, "digest": digest, "state": "inspected"}


def followups(action, read, stops, route):
    if "digest" not in read:
        return []
    pose = action["pose"]
    mode = action["mode"]
    if mode == "tight" and not read["marks"]:
        return []
    side = action["side"]
    regions = [(m["box"], m["gate"]["box"] if m["gate"] and m["gate"]["pose"] == pose else None, "read") for m in read["marks"]]
    read_numbers = {tuple(m["box"]):m["number"] for m in read["marks"]}
    for hint in read["focus"] if mode != "tight" else ():
        if not any(math.dist(center(hint["box"]), center(b)) < 10 for b, _, _ in regions):
            regions.append((hint["box"], gate_pixels(hint["gate"]) if hint.get("gate") else None, hint["reason"]))
    if not regions:
        for opening in read["gates"][:3]:
            left, top, right, bottom = gate_pixels(opening)
            for x in (left, right):
                y = top + .48 * (bottom-top)
                regions.append(([x-8,y-8,x+8,y+8], None, "post"))
    offers = []
    if mode == "revisit" and action.get("leadNumber") and not read["marks"]:
        # Depth from a roof is approximate. Start at the projected plaque and let a fresh camera read the actual pixels.
        for offset in (0, -5, 5):
            offers.append({"pose":make_pose(pose, pose["heading"]+offset,pose["pitch"],14),
                           "mode":"tight","rank":2,"side":side,"station":action["station"],
                           "leadNumber":action["leadNumber"],"context":{"pose":pose,"digest":read["digest"]}})
    for box, owner, reason in regions[:6]:
        yaw, pitch = image_ray(pose, *center(box))
        context = {"pose": pose, "digest": read["digest"], "plate": box if reason in ("read","unreadable") else None,
                   "gate": [round(n*1000/SIZE) for n in owner] if owner else None}
        if mode != "tight":
            offers.append({"pose": make_pose(pose, yaw, pitch, 8 if reason != "post" else 14), "side": side,
                           "mode": "tight", "context": context, "station": action["station"], "rank": 1 if reason=="read" else 4})
        if (mode == "revisit" and reason != "read") or reason == "post":
            continue
        aim = shifted(route.point(pose), yaw, route.depth(pose,yaw))
        height = route.point(pose).distance(aim) * math.tan(math.radians(pitch))
        others = []
        for stop in stops:
            point = route.point(stop)
            depth = point.distance(aim)
            heading = azimuth(point,aim)
            if (stop["pano"] != pose["pano"] and 3 <= point.distance(route.point(pose)) <= 22 and
                    3 <= depth <= 25 and 15 <= angular_gap(heading,yaw) <= 125):
                others.append((depth, stop["pano"], make_pose(stop, heading, math.degrees(math.atan2(height,depth)), 40)))
        for _, _, target in sorted(others)[:2]:
            offers.append({"pose": target, "side": side, "mode": "revisit", "station": action["station"],
                           "rank": 2 if reason == "read" else 5,
                           **({"leadNumber":read_numbers[tuple(box)]} if reason=="read" else {})})
    return offers

