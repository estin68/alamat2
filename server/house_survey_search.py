"""Resume a household's visual search from its saved Google Street View evidence."""

from dataclasses import dataclass
from math import atan2, cos, degrees, radians, sin, tan

from shapely.geometry import LineString, Point

from house_survey import find_stops, frame_context, opening_record
from house_survey_camera import ViewAssessment, CameraAction, project_box, reframe
from house_survey_camera_actions import MAX_CAMERA_REPAIRS, bounded_fov, check_camera_action, similar_view
from house_survey_geometry import image_box
from house_survey_gate_resolution import (duplicate_exteriors, framed_literal, locate_same_marker, read_suspect_marker,
                                          paired_plate_reads, registered_gatepost, same_marker, uncertain_slash)
from house_survey_google import SurveyError, agreed_street_marking, compare_literal
from house_survey_store import parsed, verified_prefix
from street_view_geometry import SIZE, azimuth, image_ray, make_pose


NORMAL_FOV = 10
MAX_REFRAMES_WITHOUT_PROGRESS = 3
MAX_GATEPOST_CHECKS = 2
REASONS = {
    "legible": "unreadable", "blurred": "unreadable", "hidden": "occluded",
    "clear_no_marker": "not_visible", "uncertain": "incomplete_views", "different_house": "wrong_house",
}


@dataclass
class Shot:
    row: object
    seq: int
    pose: dict | None
    search: dict
    reading: dict

    @classmethod
    def from_row(cls, row):
        return cls(row, row["seq"], parsed(row["pose"]), parsed(row["search"]) or {}, parsed(row["reading"]) or {})

    def fits(self, stage):
        role = self.row["role"]
        return self.search.get("stage", self.reading.get("surface") if role == "detail" else
                               "gate" if role == "alternate" else role) == stage



def partial_evidence(shot):
    check = shot.reading.get("zoom") or {}
    if verified_prefix(check) and check.get("sourceDigest") == shot.row["digest"] and image_box(check.get("box")):
        return check
    return None


def aim_at_marker(geo, target, pose, origin, box, surface, fov, blockers):
    # Transfer the sightline to the facade plane. Approximate depth only guides where to aim.
    _, _, frontage, door, _ = geo.target(target)
    edge = frontage if surface == "gate" else door
    if edge is not None:
        x, y = [(box[i] + box[i + 2]) * SIZE / 2000 for i in (0, 1)]
        heading, pitch = image_ray(origin, x, y)
        source = geo.local_point(origin["point"])
        camera = geo.local_point(pose["point"])
        angle = radians(heading)
        ray = LineString([source, Point(source.x + 55 * sin(angle), source.y + 55 * cos(angle))])
        marker = ray.intersection(edge)
        if marker.geom_type == "Point" and not marker.is_empty and geo.unobstructed(camera, marker, blockers):
            height = source.distance(marker) * tan(radians(pitch))
            return make_pose(pose, azimuth(camera, marker), degrees(atan2(height, camera.distance(marker))), fov)
    return {**pose, "fov": max(38, pose["fov"], fov)}


class HouseInspection:
    def __init__(self, store, run, owner, provider, geo, target, blockers, home, round_number):
        self.store, self.run, self.owner, self.provider = store, run, owner, provider
        self.geo, self.target, self.blockers = geo, target, blockers
        self.house = target["id"]
        self.order = home["seq"]
        self.round = round_number
        self.result = parsed(home["result"]) or {}
        resolution = (parsed(home["gate_result"]) or {}).get("gateResolution") or {}
        self.gate_reference = resolution if resolution.get("status") == "distinct" else None
        self.entrance = parsed(home["entrance"])
        self.shots = [Shot.from_row(row) for row in store.house_shots(run, self.house)]
        self.state = store.inspection(run, self.house) or {}
        self.camera_feedback = callable(getattr(type(provider), "repair_camera_action", None))
        if self.state.get("round") != round_number:
            first_action = self.shots[0].reading if self.shots else {}
            exterior_lead = self.camera_feedback and first_action.get("box") and first_action.get("next")
            first_stage = "exterior" if round_number == 1 or exterior_lead else "door"
            # The recorded station indices still refer to the menu Sol saw in round one.
            options = self.state.get("options") if exterior_lead and self.state.get("stage") == "exterior" else None
            self.state = {"stage": first_stage, "round": round_number}
            if options is not None:
                self.state["options"] = options
        self.stage = self.state["stage"]
        self.facing = "gate" if self.stage == "exterior" else self.stage
        self.revisit = bool(self.state.get("revisit"))
        self.photos = [shot for shot in self.shots if shot.pose and shot.row["filename"]]
        self.stage_photos = [shot for shot in self.photos if shot.fits(self.stage)]
        self.lessons = []

    def shared_gate(self):
        if self.gate_reference:
            return None
        reference = next((view for view in self.photos if view.row["role"] == "exterior" and view.search.get("gateBox")), None)
        if not reference:
            return None
        for home in self.store.houses(self.run):
            if abs(home["seq"] - self.order) != 1:
                continue
            shots = self.store.house_shots(self.run, home["id"])
            if not shots:
                continue
            if duplicate_exteriors(reference.row, shots[0], self.geo, (self.target, parsed(home["target"]))):
                return home["seq"]
        return None

    def raw(self, shot):
        raw = self.store.photo(self.run, shot.row["filename"], digest=shot.row["digest"])
        if raw is None:
            raise SurveyError("missing_evidence", "The original Street View photo is missing or has changed.", 409)
        return raw

    def checkpoint(self):
        self.store.save_inspection(self.run, self.owner, self.house, self.state)

    def options(self):
        if "options" not in self.state:
            stops = {stop["pano"]: stop for s in self.shots for stop in s.search.get("stops", [])}
            for shot in self.photos:
                stops.setdefault(shot.pose["pano"], shot.pose)
            samples = self.geo.stations(self.target, role=self.facing, include_oblique=True)
            existing = list(stops.values())
            allowed, _ = self.geo.camera_search(self.target, existing, self.blockers, role=self.facing, include_oblique=True)
            if len(allowed) < 3:
                visited = [sample for shot in self.shots for sample in shot.search.get("samples", [])]
                samples = [sample for sample in samples if sample not in visited]
                existing = find_stops(self.provider, samples, existing)
                allowed, _ = self.geo.camera_search(self.target, existing, self.blockers, role=self.facing, include_oblique=True)
            self.state["options"] = [self.geo.shot(self.target, stop, self.facing) for stop in allowed]
            self.checkpoint()
        return self.state["options"]

    def persist(self, pose, *, action, source, basis=None, focus=None, trigger=None, camera_step=None):
        index = self.shots[-1].seq + 1
        metadata = {"stage": self.stage, "action": action, "captureSource": source, "requestedSource": source,
                    "directedBy": self.provider.vision_model, "lessonIds": [item["id"] for item in self.lessons],
                    "basedOn": basis.seq if basis else None, "subjectBox": focus}
        if camera_step is not None:
            metadata["cameraStep"] = camera_step
        role = "detail" if focus else self.stage
        self.store.prepare_shot(self.run, self.owner, self.house, index, role, {**pose, "role": self.stage},
                                metadata, version=self.target.get("outlineVersion", 1), trigger=trigger)

    def take_photo(self, shot):
        frame = self.store.recovered_photo(self.run, self.house, shot.seq)
        source = shot.search.get("captureSource", "static")
        if not frame and source == "native":
            frame = self.provider.native_frame(shot.pose)
            if not frame:
                source = "static_fallback"
        if not frame:
            frame = self.provider.frame(shot.pose)
        extension, raw = frame or (None, None)
        self.store.save_photo(self.run, self.owner, self.house, shot.seq, extension, raw, capture_source=source)

    def observed(self, shot):
        return (shot.reading.get("stage") == self.stage and shot.reading.get("revisit") is self.revisit
                and shot.reading.get("recheckEpoch") == self.state.get("recheckEpoch"))

    def frontage_reference(self, shot):
        if self.gate_reference:
            match = next((view for view in self.photos if view.seq == self.gate_reference["attempt"]
                          and view.row["digest"] == self.gate_reference["sourceDigest"]), None)
            if match:
                return match
        initial = next((view for view in self.photos if view.row["role"] == "exterior" and view.pose["fov"] >= 45), None)
        if initial:
            return initial
        return next((view for view in self.photos if view.pose["fov"] >= 45), shot)

    def near_reference_gate(self, pose, box):
        reference = next((view for view in self.photos if view.row["role"] == "exterior"
                          and view.pose["pano"] == pose["pano"] and view.search.get("gateBox")), None)
        if self.gate_reference and self.photos:
            reference = self.frontage_reference(self.photos[0])
        if not reference or reference.pose["pano"] != pose["pano"] or not (marker := project_box(pose, box, reference.pose)):
            return False
        gate_box = self.gate_reference["gateBox"] if self.gate_reference else reference.search["gateBox"]
        manually_joined = len(self.target.get("previousOrders", [])) > 1
        if not manually_joined and not self.geo.opening(self.target, reference.pose, gate_box, "gate",
                                                        self.blockers, whole_sign=True):
            return False
        left, top, right, bottom = gate_box
        # A marker can be attached to a gatepost or to the short wall immediately beside it.
        width, height = right - left, bottom - top
        x, y = (marker[0] + marker[2]) / 2, (marker[1] + marker[3]) / 2
        return left - .35 * width <= x <= right + .35 * width and top - .4 * height <= y <= bottom

    def station_menu(self, shot):
        options = self.options()
        used_stations = {s.pose["pano"] for s in self.stage_photos}
        camera = self.geo.local_point(shot.pose["point"])
        yaw = radians(shot.pose["heading"])
        available = []
        for i, option in enumerate(options, 1):
            other = self.geo.local_point(option["point"])
            sideways = (other.x - camera.x) * cos(yaw) - (other.y - camera.y) * sin(yaw)
            available.append({"station": i, "angle": option["viewAngle"], "fieldOfView": option["fov"],
                              "metersRightOfCurrent": round(sideways, 1), "alreadySeen": option["pano"] in used_stations})
        return available

    def inspect(self, shot):
        raw = self.raw(shot)
        if shot.search.get("action") == "partial_angle":
            self.inspect_partial_angle(shot, raw)
            return
        context = frame_context(self.geo, self.target, shot.pose, scale=1000)
        context += f" Current field of view {shot.pose['fov']} degrees."
        if step := shot.search.get("cameraStep"):
            context += f" This is the actual capture for camera step {step}, using {shot.search.get('captureSource')}."
        if self.gate_reference:
            self.state["gateConflict"] = None
            context += f" The individually matched home has this visible appearance: {self.gate_reference['cue']}."
        elif "gateConflict" not in self.state:
            self.state["gateConflict"] = self.shared_gate()
        if self.state["gateConflict"]:
            context += (" Two neighboring surveys framed the same gate. Verify the distinct physical gate in this "
                        "household's footprint and choose a different viewpoint when the current gate belongs next door.")
        elif not self.gate_reference and (gate := shot.search.get("gateBox")):
            context += f" This home's gate was located in region {gate}. Include both posts and its adjoining wall."
        focus = shot.search.get("subjectBox") or shot.reading.get("box")
        # Include an earlier wide view when a close-up cannot establish which front yard it came from.
        images = [(raw, f"Current image. {context}", focus)]
        reference = self.frontage_reference(shot)
        reference_context = frame_context(self.geo, self.target, reference.pose, scale=1000)
        if self.gate_reference:
            reference_context = (f"The designated home's verified private entrance is {self.gate_reference['cue']}. "
                                 f"Its visible gate occupies {self.gate_reference['gateBox']} within this overview.")
        elif not self.state["gateConflict"] and (gate := reference.search.get("gateBox")):
            reference_context += f" The designated gate approximately occupies region {gate}."
        boundary = self.target.get("gateBoundary") or {}
        match = next((view for view in boundary.get("views", []) if view["pose"]["pano"] == shot.pose["pano"]), None)
        surveyed_view = self.store.frontage_photo(boundary["run"], match["sha256"]) if match and boundary.get("run") else None
        reference_raw = surveyed_view or self.raw(reference)
        if surveyed_view:
            reference_context = (f"The verified private entrance is {boundary['cue']}. Its left and right posts meet "
                                 f"the ground at {match['leftPost']} and {match['rightPost']} in this reference image "
                                 "on a 0–1000 scale. Include their outer faces when assessing a wall-mounted plaque.")
        if surveyed_view or reference.seq != shot.seq:
            images.append((reference_raw, f"Reference for the target's own gate and facade. {reference_context}", None))
        history = [{"photo": s.seq, "capture": s.search.get("captureSource", "static"),
                    "angle": s.pose["heading"], "fov": s.pose["fov"], "reason": s.reading.get("reason"),
                    "sameStation": s.pose["pano"] == shot.pose["pano"]}
                   for s in self.stage_photos[-7:] if s.seq != shot.seq]
        from house_survey_lessons import camera_guidance

        self.lessons = camera_guidance(self.store, self.run, self.house, self.stage)
        lesson_cues = [{key: item[key] for key in ("surface", "cue", "method", "technique")} for item in self.lessons]
        pending = self.state.get("observation") or {}
        if self.camera_feedback and (pending.get("attempt"), pending.get("digest")) == (shot.seq, shot.row["digest"]):
            observation = ViewAssessment.model_validate(pending["view"])
            action = CameraAction.model_validate(pending["action"])
        else:
            observation, action = self.provider.choose_survey_action(
                role=self.stage, frames=images, stations=self.station_menu(shot), history=history, lessons=lesson_cues)
            self.state["latestLesson"] = max((item["id"] for item in self.store.camera_lessons(self.run)), default=0)
            if self.camera_feedback:
                self.state["observation"] = {"attempt": shot.seq, "digest": shot.row["digest"],
                                             "view": observation.model_dump(), "action": action.model_dump()}
            self.checkpoint()
        box = image_box(observation.plaque)
        literal, _ = framed_literal(observation.number, observation.street_marking)
        surface = observation.surface
        located = bool(observation.state != "different_house" and box and surface in ("door", "gate") and
                       (self.geo.opening(self.target, shot.pose, box, surface, self.blockers, whole_sign=True)
                        or (surface == "gate" and self.near_reference_gate(shot.pose, box))))
        opening = image_box(observation.opening)
        opening_surface = surface if self.stage == "exterior" and surface in ("door", "gate") else self.facing
        checked = bool(opening and self.geo.opening(self.target, shot.pose, opening, opening_surface, self.blockers))
        reason = "wrong_house" if box and not located else REASONS[observation.state]
        reading = {"reason": reason, "box": box, "surface": surface, "belongs": located,
                   "cue": observation.cue, "stage": self.stage, "revisit": self.revisit,
                   "checkedOpening": opening_surface if checked else None, "next": action.model_dump(),
                   "lessonIds": [item["id"] for item in self.lessons]}
        if self.state.get("recheckEpoch"):
            reading["recheckEpoch"] = self.state["recheckEpoch"]
        if checked:
            openings = parsed(shot.row["openings"]) or {}
            self.store.save_openings(self.run, self.owner, self.house, shot.seq,
                                     {**openings, opening_surface: opening, "targetVisible": True})
            self.entrance = opening_record(self.geo, self.target, shot.row,
                                           {opening_surface: opening, "targetVisible": True}, self.entrance, self.blockers)
            self.store.finish_capture(self.run, self.owner, self.house, self.entrance)
        blind_crop = None
        if (literal and located and not self.state["gateConflict"] and self.stage in (surface, "exterior")
                and observation.state == "legible" and not uncertain_slash(literal, shot.pose, box)):
            ownership = self.provider.verify_plate_house(raw, box, context, reference_raw, reference_context)
            if (ownership["sameHouse"] and ownership["surface"] == surface
                    and not self.store.neighbor_has_plate(self.run, self.house, literal)):
                blind, crop = blind_crop = self.provider.blind_read(raw, box)
                full = {"number": observation.number, "streetMarking": observation.street_marking,
                        "inscription": observation.inscription}
                number, code, inscription = paired_plate_reads(full, blind)
                if number and not uncertain_slash(number, shot.pose, box):
                    self.confirm(shot, reading, number, code, {"number": number, "streetMarking": code}, crop,
                                 inscription=inscription)
                    return
                reading["reason"] = "conflicting_reads" if blind.get("number") else "unreadable"
            else:
                reading.update(reason="wrong_house", belongs=False)
        if shot.reading:
            previous = shot.reading.get("previous") or {key: shot.reading[key] for key in ("reason", "box", "surface")
                                                        if key in shot.reading}
            reading["previous"] = previous
            for key in ("zoom", "gatepostCheck"):
                if key in shot.reading:
                    reading[key] = shot.reading[key]
        if reading["reason"] in ("wrong_house", "unreadable", "conflicting_reads") and box and self.stage in ("exterior", surface):
            registration = registered_gatepost(self.target, shot.pose, box)
            has_target_opening = self.gate_reference or surveyed_view or reference.search.get("gateBox")
            overview = (reference_raw, reference_context) if (located and has_target_opening
                             and not self.state["gateConflict"]) else None
            if (registration or overview) and self.check_gatepost(
                    shot, raw, reading, registration, overview=overview, blind_crop=blind_crop):
                return
        self.store.save_reading(self.run, self.owner, self.house, shot.seq, reading)

    def check_gatepost(self, shot, raw, reading, reference, *, overview=None, blind_crop=None):
        attempts = [s for s in self.photos if s.reading.get("gatepostCheck")]
        if len(attempts) >= MAX_GATEPOST_CHECKS or shot.reading.get("gatepostCheck"):
            return False
        box = reading["box"]
        for previous in attempts:
            # Try new pixels once. Avoid paying twice for the same plaque at essentially the same scale.
            if previous.pose["pano"] == shot.pose["pano"] and shot.pose["fov"] > .65 * previous.pose["fov"]:
                prior = project_box(previous.pose, previous.reading["gatepostCheck"]["box"], shot.pose)
                if prior and same_marker(box, prior):
                    return False
        check, crop = read_suspect_marker(self.store, self.provider, raw, box, reference, shot.pose,
                                         overview=overview, blind_crop=blind_crop)
        return self.save_gatepost(shot, reading, check, crop)

    def save_gatepost(self, shot, reading, check, crop):
        reading["gatepostCheck"] = {"box": check["box"], "reason": check["reason"]}
        if check["reason"] == "confirmed":
            if not self.store.neighbor_has_plate(self.run, self.house, check["literal"]):
                self.confirm(shot, reading, check["literal"], check["streetMarking"],
                             {"number": check["blindLiteral"], "streetMarking": check["streetMarking"]}, crop,
                             gatepost=check)
                return True
            check.update(reason="ambiguous", candidate=check["literal"], literal=None, ownershipVerified=False)
            reading["gatepostCheck"]["reason"] = check["reason"]
        if check["reason"] == "partial_plate":
            reading.update(belongs=True, visiblePrefix=check["visiblePrefix"], surface=check["surface"], mount=check["mount"])
        reading["reason"] = check["reason"]
        self.store.save_reading(self.run, self.owner, self.house, shot.seq, reading, zoom=check, crop=crop)
        return True

    def inspect_partial_angle(self, shot, raw):
        reading = {"reason": "occluded", "stage": self.stage, "surface": self.facing, "revisit": self.revisit,
                   "recheckEpoch": self.state.get("recheckEpoch")}
        lead = next((other for other in self.photos if other.seq == shot.search.get("basedOn")
                     and other.pose["pano"] != shot.pose["pano"]), None)
        if lead and (prior := partial_evidence(lead)):
            original = self.raw(lead)
            marker = locate_same_marker(self.provider, original, prior["box"], raw)
            if marker and marker["surface"] == prior["surface"]:
                box = marker["box"]
                reading.update(box=box, surface=marker["surface"], belongs=False)
                overview = (original, f"The marker verified on the target household is at {prior['box']} in the second image. "
                                      "Trace this same fixture to the same gatepost or front door.")
                check, crop = read_suspect_marker(self.store, self.provider, raw, box, None, shot.pose, overview=overview)
                if found := verified_prefix(check):
                    known = prior["visiblePrefix"]
                    if not (found.startswith(known) or known.startswith(found)):
                        check.update(reason="conflicting_reads", ownershipVerified=False, candidate=found)
                        check.pop("visiblePrefix")
                check["referenceAttempt"] = lead.seq
                self.save_gatepost(shot, reading, check, crop)
                return
        self.store.save_reading(self.run, self.owner, self.house, shot.seq, reading)

    def partial_lead(self, *, surface=None):
        leads = [(shot, check) for shot in self.photos if (check := partial_evidence(shot))
                 and (surface is None or check["surface"] == surface)]
        best = max(leads, key=lambda item: (len(item[1]["visiblePrefix"]), -item[0].pose["fov"]), default=None)
        return best if best and all(best[1]["visiblePrefix"].startswith(check["visiblePrefix"]) for _, check in leads) else None

    def try_partial_angle(self, lead, check, action):
        from house_survey_reverse import row_stations

        if self.state.get("partialAngleTried") or any(shot.search.get("action") == "partial_angle" for shot in self.shots):
            return False
        options = self.options()
        used = {shot.pose["pano"] for shot in self.photos}
        stations = {pose["pano"]: pose for pose in options if pose["pano"] not in used}
        if not stations and check["surface"] == "gate":
            stations = {pose["pano"]: pose for pose in row_stations(self.store, self.run, self.geo, self.target,
                                                                    self.blockers) if pose["pano"] not in used}
        candidates = list(stations.values())[:6]
        station = action.get("station")
        if action.get("kind") == "move" and station and 1 <= station <= len(options) and options[station - 1] in candidates:
            selected, fov = options[station - 1], action.get("fov")
        elif candidates:
            camera = self.geo.local_point(lead.pose["point"])
            yaw = radians(lead.pose["heading"])
            nearby = []
            for i, pose in enumerate(candidates, 1):
                other = self.geo.local_point(pose["point"])
                side = (other.x - camera.x) * cos(yaw) - (other.y - camera.y) * sin(yaw)
                nearby.append({"station": i, "metersRightOfCurrent": round(side, 1),
                               "angle": pose.get("viewAngle"), "alreadySeen": False})
            _, next_view = self.provider.choose_survey_action(
                role=check["surface"], frames=[(self.raw(lead), "The same fixed plaque is partially readable. "
                    "Choose a different offered panorama and usable zoom to expose the remaining characters. "
                    "Choose move or finish_surface if none can improve the view.", check["box"])],
                stations=nearby, history=[{"photo": lead.seq, "reason": "partial_plate", "fov": lead.pose["fov"]}], lessons=[])
            if next_view.kind == "move" and next_view.station and 1 <= next_view.station <= len(candidates):
                selected, fov = candidates[next_view.station - 1], next_view.fov
            else:
                selected, fov = None, None
        else:
            selected, fov = None, None
        if selected:
            facing = aim_at_marker(self.geo, self.target, selected, lead.pose, check["box"], check["surface"],
                                   bounded_fov(fov, selected["fov"], minimum=15), self.blockers)
            self.persist(facing, action="partial_angle", source="native", basis=lead, trigger="partial_plate")
            return True
        self.state["partialAngleTried"] = True
        self.checkpoint()
        return False

    def confirm(self, shot, reading, literal, marking, blind, crop, *, gatepost=None, inscription=None):
        partial = self.partial_lead()
        prefix = verified_prefix(self.result) or (partial[1]["visiblePrefix"] if partial else None)
        if prefix and not compare_literal(literal).startswith(prefix):
            conflict = {**shot.reading, **reading, "reason": "conflicting_reads", "candidate": literal, "belongs": False}
            self.store.save_reading(self.run, self.owner, self.house, shot.seq, conflict)
            return
        marking = agreed_street_marking(marking, blind.get("streetMarking"))
        source = shot.search.get("captureSource", "static")
        method = "native" if source == "native" else shot.search.get("action", "overview")
        if gatepost:
            reading.update(surface=gatepost["surface"], cue=gatepost["mount"], belongs=True,
                           mount=gatepost["mount"])
        reading.pop("visiblePrefix", None)
        reading.update(reason="confirmed", literal=literal, streetMarking=marking)
        result = {"plate": literal, "reason": "confirmed", "attempt": shot.seq, "box": reading["box"],
                  "model": self.provider.vision_model, "captureSource": source, "streetMarking": marking,
                  "surface": reading["surface"], "readsAgreed": True, "ownershipVerified": True,
                  "blindLiteral": blind["number"], "verificationBasis": "target_frontage_crop"}
        if inscription := inscription or (gatepost or {}).get("inscription"):
            reading["inscription"] = result["inscription"] = inscription
        if gatepost:
            result.update({key: gatepost[key] for key in ("mount", "verificationBasis", "frontageReference", "referenceAttempt")
                           if key in gatepost})
        if expected := self.state.get("numberHint"):
            matches = compare_literal(expected) == compare_literal(literal)
            result["hintCheck"] = {"status": "matched" if matches else "different", "expected": expected, "observed": literal}
        self.store.finish_reading(self.run, self.owner, self.house, result, self.entrance,
                                  lesson=(reading["surface"], reading["cue"], method), crop=crop, reading=reading,
                                  first_round=self.round == 1)

    def can_reframe(self, shot, region, *, plaque=False):
        surface = shot.reading.get("surface") if plaque else self.facing
        registered = (plaque and shot.reading.get("gatepostCheck", {}).get("reason") in ("unreadable", "partial_plate")
                      and registered_gatepost(self.target, shot.pose, region))
        return bool(region and (registered or
            self.geo.opening(self.target, shot.pose, region, surface, self.blockers, whole_sign=plaque)
            or (surface == "gate" and self.near_reference_gate(shot.pose, region))))

    def try_reframe(self, shot, region, fov, source, *, plaque=False):
        if not self.can_reframe(shot, region, plaque=plaque):
            return False
        adjustment = reframe(shot.pose, region, fov)
        if not adjustment:
            return False
        pose, focus = adjustment
        related = [other for other in self.shots if other.pose and other.fits(self.stage) and
                   other.pose["pano"] == pose["pano"]]
        same_source = [other for other in related if other.search.get("requestedSource", other.search.get("captureSource", "static")) == source]
        reframes = [other for other in same_source if other.search.get("action") == "reframe"]
        if any(similar_view(other.pose, pose) for other in same_source) or len(reframes) >= MAX_REFRAMES_WITHOUT_PROGRESS:
            return False
        self.persist(pose, action="reframe", source=source, basis=shot, focus=focus if plaque else None,
                     trigger=shot.reading.get("reason"))
        return True

    def movement(self, current, action, options):
        station = action.get("station")
        if action.get("kind") == "move" and station is not None and 1 <= station <= len(options):
            chosen = options[station - 1]
            options = [chosen, *[stop for stop in options if stop is not chosen]]
        used = {shot.pose["pano"] for shot in self.shots if shot.pose and shot.fits(self.stage) and
                (shot.row["state"] == "no_image" or shot.row["filename"])}
        for pose in options:
            if pose["pano"] in used:
                continue
            same_station = current and current.pose["pano"] == pose["pano"]
            if same_station and len(options) > 1:
                continue
            pose = {**pose, "fov": bounded_fov(action.get("fov"), pose["fov"], minimum=35)}
            self.persist(pose, action="move", source="static" if self.stage == "door" else "native", basis=current,
                         trigger=current.reading.get("reason") if current else None)
            return True
        return False

    def follow_camera_request(self, shot, action):
        epoch = self.state.get("recheckEpoch") or ""
        scope = f"{self.round}/{self.stage}/{epoch}/{self.revisit}"
        steps = self.store.camera_steps(self.run, self.house, shot.seq, scope)
        views = [(item.seq, item.pose, item.search.get("captureSource", "static")) for item in self.photos]
        visited = {item.pose["pano"] for item in self.shots if item.pose and item.fits(self.stage)}
        options = self.options()
        marker = shot.reading.get("box")
        plausible = shot.reading.get("belongs") or shot.reading.get("gatepostCheck", {}).get("reason") == "unreadable"

        def check(request):
            result = check_camera_action(request, shot.pose, options, views, plaque=marker,
                can_aim=lambda region: self.can_reframe(shot, region, plaque=bool(plausible and region == marker)),
                move_source="static" if self.stage == "door" else "native", visited=visited, near_duplicates=True)
            if result["status"] == "ready" and request["kind"] in ("native", "reframe"):
                reframes = sum(item.pose and item.pose["pano"] == shot.pose["pano"] and item.fits(self.stage)
                               and item.search.get("action") in ("native", "reframe") for item in self.photos)
                if reframes >= MAX_REFRAMES_WITHOUT_PROGRESS:
                    return {"status": "rejected", "reason": "reframe_limit"}
            return result

        def record(request, *, repair=False):
            return self.store.save_camera_step(self.run, self.owner, self.house, shot.seq, scope, epoch,
                                               self.provider.vision_model, request, check(request), repair=repair)

        step = steps[-1] if steps else record(action)
        repairs = self.store.camera_repairs(self.run, self.house, epoch)
        while True:
            result = step["result"]
            if result["status"] == "finished":
                return False
            if result["status"] == "ready":
                linked = next((item for item in self.shots if item.search.get("cameraStep") == step["id"]), None)
                if not linked:
                    focus = result["focus"] if plausible and (image_box(step["request"].get("region")) or marker) == marker else None
                    self.persist(result["pose"], action=step["request"]["kind"], source=result["source"],
                                 basis=shot, focus=focus, trigger=shot.reading.get("reason"), camera_step=step["id"])
                    return True
                if linked.row["state"] != "no_image":
                    return False
                result = {"status": "rejected", "reason": "no_image", "failedAttempt": linked.seq}
            if repairs >= MAX_CAMERA_REPAIRS:
                return False
            frames = [(self.raw(shot), f"Current photo {shot.seq} at {shot.pose['fov']} degrees. "
                       + frame_context(self.geo, self.target, shot.pose, scale=1000))]
            reused = next((item for item in self.photos if item.seq == result.get("existingAttempt")), None)
            reference = reused or self.frontage_reference(shot)
            if reference.seq != shot.seq:
                frames.append((self.raw(reference), f"Reference photo {reference.seq} of this home's gate and both posts."))
            correction = self.provider.repair_camera_action(role=self.stage, frames=frames, stations=self.station_menu(shot),
                                                            requested=step["request"], feedback=result)
            step = record(correction.model_dump(), repair=True)
            repairs += 1

    def choose_next(self, current):
        action = current.reading.get("next", {}) if current else {}
        if self.stage != "exterior" and (partial := self.partial_lead(surface=self.facing)):
            lead, check = partial
            if (current is lead and action.get("kind") == "native" and lead.pose["fov"] > 18
                    and not any(shot.search.get("basedOn") == lead.seq for shot in self.shots)
                    and self.try_reframe(lead, check["box"], bounded_fov(action.get("fov"), 15), "native", plaque=True)):
                return
            if self.try_partial_angle(lead, check, action if current is lead else {}):
                return
        if current and self.camera_feedback and action:
            if not self.follow_camera_request(current, action):
                self.advance_surface()
            return
        if current and action.get("kind") in ("reframe", "native") and not partial_evidence(current):
            source = "native" if action["kind"] == "native" else "static"
            region = image_box(action.get("region")) or current.reading.get("box")
            plausible = (current.reading.get("belongs") or
                         current.reading.get("gatepostCheck", {}).get("reason") == "unreadable")
            plaque = plausible and self.stage in ("exterior", current.reading.get("surface")) and region == current.reading.get("box")
            fov = bounded_fov(action.get("fov"), current.pose["fov"])
            if self.try_reframe(current, region, fov, source, plaque=plaque):
                return
        if action.get("kind") == "move" and self.movement(current, action, self.options()):
            return
        # A reported physical marker is still a lead when a requested action repeats a view.
        for shot in reversed(self.photos):
            reading = shot.reading
            needs_detail = reading.get("gatepostCheck", {}).get("reason") == "unreadable"
            if partial_evidence(shot):
                continue
            if (reading.get("belongs") or needs_detail) and self.stage in ("exterior", reading.get("surface")) and reading.get("box"):
                if needs_detail and any(s.search.get("basedOn") == shot.seq and s.search.get("action") == "reframe"
                                        for s in self.shots):
                    continue
                fov = max(NORMAL_FOV, min(16, shot.pose["fov"] / 2))
                if self.try_reframe(shot, reading["box"], fov, "native", plaque=True):
                    return
        needs_view = (not current or (self.stage != "exterior" and
                      (current.reading.get("reason") != "not_visible" or not current.reading.get("checkedOpening"))))
        if needs_view and self.movement(current, action, self.options()):
            return
        self.advance_surface()

    def advance_surface(self):
        if self.stage != "gate":
            self.state = {key: value for key, value in self.state.items() if key not in ("options", "observation")}
            self.state["stage"] = "door" if self.stage == "exterior" else "gate"
            self.checkpoint()
            return
        self.finish_unresolved()

    def finish_unresolved(self):
        checked = {s.reading.get("checkedOpening") for s in self.photos if s.reading.get("reason") == "not_visible"}
        priority = ("conflicting_reads", "unreadable", "occluded", "wrong_house", "incomplete_views", "not_visible")
        best = next((shot for reason in priority for shot in reversed(self.photos) if shot.reading.get("reason") == reason), None)
        if not best:
            reason = "incomplete_views" if self.photos else "no_station"
        else:
            reason = best.reading["reason"]
        if {"door", "gate"}.issubset(checked) and not any(s.reading.get("belongs") for s in self.photos):
            reason = "possible_no_plate"
        elif reason == "not_visible":
            reason = "incomplete_views"
        result = {"plate": None, "reason": reason, "attempt": best.seq if best else (self.photos[-1].seq if self.photos else None),
                  "box": best.reading.get("box") if best else None, "rechecked": self.revisit}
        saved_prefix = verified_prefix(self.result)
        if saved_prefix:
            result.update(self.result, rechecked=self.revisit)
        if partial := self.partial_lead():
            shot, check = partial
            if not saved_prefix or check["visiblePrefix"].startswith(saved_prefix):
                result.update({key: check[key] for key in ("reason", "visiblePrefix", "box", "model", "surface", "mount",
                               "readsAgreed", "ownershipVerified", "verificationBasis", "frontageReference", "referenceAttempt")
                               if key in check}, attempt=shot.seq, plate=None)
        if expected := self.state.get("numberHint"):
            result["hintCheck"] = {"status": "unreadable", "expected": expected, "observed": None}
        if (other := self.state.get("gateConflict")) and not result.get("ownershipVerified"):
            result.update(reason="ambiguous", sharedGateWith=other)
        self.store.finish_reading(self.run, self.owner, self.house, result, self.entrance)

    def read_first_gate(self):
        first = next((shot for shot in self.shots if shot.row["role"] == "exterior"), None)
        proof = first if first and first.row["filename"] else None
        gate = image_box(proof.search.get("gateBox")) if proof else None
        if gate and not (self.entrance or {}).get("gate"):
            self.entrance = opening_record(self.geo, self.target, proof.row, {"targetVisible": True, "gate": gate},
                                           self.entrance, self.blockers)
        if proof and self.result.get("plate") and self.result.get("attempt") == proof.seq:
            self.store.finish_gate(self.run, self.owner, self.house, self.result, self.entrance)
            return
        if proof and not self.observed(proof):
            self.inspect(proof)
            return
        reason = proof.reading.get("reason") if proof else (first.row["state"] if first else "no_station")
        result = {"plate": None, "reason": reason or "incomplete_views", "attempt": proof.seq if proof else None,
                  "box": proof.reading.get("box") if proof else None}
        if proof and (check := partial_evidence(proof)):
            result.update(check)
        self.store.finish_gate(self.run, self.owner, self.house, result, self.entrance)

    def step(self):
        if self.round == 1:
            self.read_first_gate()
            return
        if self.shots[-1].row["state"] == "planned":
            self.take_photo(self.shots[-1])
            return
        unread = next((shot for shot in self.stage_photos if not self.observed(shot)), None)
        if unread:
            self.inspect(unread)
            return
        self.choose_next(self.stage_photos[-1] if self.stage_photos else None)
