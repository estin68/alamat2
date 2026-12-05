"""The household survey's only capture and recognition workflow."""

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from threading import Event, Lock, Thread

from shapely.geometry import Point, mapping, shape

from street_view_geometry import SIZE, azimuth, pose_id, ray_pixel
from house_survey_camera import (focused_pixels, frame_measured_gate, matches_gate_span, measured_gate_frame,
                                 observe_entrance, observe_plate, photo_gate_posts)
from house_survey_demo import demo_enabled, demo_outlines
from house_survey_geometry import SurveyGeometry, coordinate, detail_pose, image_box, position, selection
from house_survey_google import GoogleSurvey, SurveyError, google_configuration, open_frame, plate_literal, survey_model, survey_tiles
from house_survey_preview import drawn_outlines, saved_outlines
from house_survey_report import REASONS, ROLES, write_reports
from house_survey_store import Interrupted, SurveyStore, encode, parsed, verified_prefix


LOG = logging.getLogger(__name__)
RUN_ID = r"hs-[0-9a-f]{32}"
HOUSE_ID = r"[0-9a-f]{32}"
ATTEMPTS = 3
REASON_PRIORITY = ("ambiguous", "wrong_house", "unreadable", "occluded", "not_visible",
                   "possible_no_plate", "incomplete_views", "no_image", "no_station", "no_coverage")


def nonce_of(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{12,90}", value):
        raise SurveyError("invalid_request_id", "The survey requires a valid request ID.", 400)
    return value


def provider_for(source):
    if source != "google":
        raise SurveyError("unknown_source", "Supported survey sources are Google Maps and Google Street View.", 400)
    return GoogleSurvey


def require_live_mode():
    if demo_enabled():
        GoogleSurvey.check_access()


def selected_area(body):
    area = selection(body.get("selection"))
    start = position(body.get("start"))
    if not area.buffer(.0000001).covers(start):
        raise SurveyError("invalid_start", "The starting point must be on or inside the survey boundary.", 400)
    return area, start


def endpoints(geo, target, pose, surface, scale=SIZE):
    _, _, front, door, _ = geo.target(target)
    edge = front if surface == "gate" else door
    if edge is None:
        return "unknown"
    camera = geo.local_point(pose["point"])
    pixels = [ray_pixel(pose, azimuth(camera, Point(p)), 0) for p in (edge.coords[0], edge.coords[-1])]
    if any(p is None for p in pixels):
        return "partly outside the frame"
    span = sorted(round(p[0] * scale / SIZE) for p in pixels)
    return f"x={max(0, span[0])} to x={min(scale, span[1])}" if span[0] < scale and span[1] > 0 else "outside the frame"


def frame_context(geo, target, pose, scale=SIZE):
    role = pose.get("role")
    if role == "alternate":
        role = "gate"
    focus = {"door": "The primary subject is the actual house entrance behind the outer gate. Locate the door itself.",
             "gate": "Look across the entire outer gate and its posts for the same home.",
             "exterior": "The centered subject is the entire target house frontage, from outside on its public road."}.get(role, "")
    coordinates = "on a 0–1000 normalized horizontal scale" if scale != SIZE else f"in native pixels of the {SIZE}-pixel-wide image"
    return ("The camera points toward one house. Its exterior frontage projects to "
            f"{endpoints(geo, target, pose, 'gate', scale)}, and its front wall to {endpoints(geo, target, pose, 'door', scale)} "
            f"{coordinates}. {focus} Treat the spans as geometry hints. The target may be partly out of frame. "
            "Avoid numbers, doors and gate posts of adjacent homes.")


def opening_record(geo, target, shot, visible, prior, blockers):
    pose = parsed(shot["pose"])
    entrance = dict(prior or {"gate": None, "door": None, "primary": None, "status": "unlocated", "gateFree": False, "basis": {}})
    if visible.get("targetVisible"):
        for surface in ("gate", "door"):
            point = geo.opening(target, pose, visible.get(surface), surface, blockers)
            if point and entrance[surface] is None:
                entrance[surface] = point
                entrance["basis"][surface] = {"attempt": shot["seq"], "method": "ray_to_frontage",
                                                "box": image_box(visible.get(surface))}
        entrance["gateSeen"] = bool(entrance.get("gateSeen") or image_box(visible.get("gate")) or entrance["gate"])
        entrance["gateFree"] = not entrance["gateSeen"] and (entrance["gateFree"] or
                                      (bool(visible.get("gateFree")) and bool(entrance["door"])))
        entrance["primary"] = entrance["gate"] or (entrance["door"] if entrance["gateFree"] else None)
        entrance["status"] = "estimated" if entrance["primary"] else "unlocated"
    return entrance


def checked_opening(geo, target, role, pose, visible, blockers):
    if not pose or role == "detail" or not visible.get("targetVisible"):
        return None
    surface = "door" if role == "door" else "gate"
    opening = image_box(visible.get(surface))
    if not opening or min(*opening[:2], 1000 - opening[2], 1000 - opening[3]) < 5:
        return None
    return surface if geo.opening(target, pose, opening, surface, blockers) else None


def assess(geo, target, shot, input_result, blockers, visible):
    pose = parsed(shot["pose"])
    literal = plate_literal(input_result.get("literal"))
    state = input_result.get("state")
    reason = state if state in ("visible", "not_visible", "unreadable", "occluded", "wrong_house", "ambiguous") else "ambiguous"
    box = image_box(input_result.get("box"))
    surface = input_result.get("surface")
    checked = checked_opening(geo, target, shot["role"], pose, visible, blockers)
    located = bool(box and surface in ("gate", "door") and geo.opening(target, pose, box, surface, blockers, whole_sign=True))
    if reason == "visible":
        if not located or (shot["role"] != "detail" and not visible.get("targetVisible")):
            reason = "wrong_house" if box and surface in ("gate", "door") else "ambiguous"
        elif shot["role"] == "door" and checked != "door":
            reason = "occluded"
        elif literal and input_result.get("agrees") is True:
            reason = "confirmed"
        else:
            reason = "unreadable"
    return {"reason": reason, "literal": literal, "box": box, "surface": surface,
            "belongs": located, "checkedOpening": checked}


def find_stops(provider, samples, existing=()):
    stops = {stop["pano"]: stop for stop in existing}
    for sample in samples:
        if found := provider.metadata(sample):
            stops[found["pano"]] = found
    return list(stops.values())


class SurveyService:
    def __init__(self, store=None, providers=None):
        self.store = store or SurveyStore()
        self.providers = providers or provider_for
        self.queue_source = "google" if providers is None else None
        self.wake = Event()
        self.thread = None
        self.reflections_thread = None
        self.lock = Lock()
        self.review_lock = Lock()

    @staticmethod
    def configuration():
        return {"google": google_configuration(), "model": survey_model(), "demo": demo_enabled(), "reasons": REASONS, "roles": ROLES}

    def start(self):
        from house_survey_lessons import reflection_worker

        with self.lock:
            if self.thread is None or not self.thread.is_alive():
                self.thread = Thread(target=self.work, daemon=True, name="alamat household survey")
                self.thread.start()
            if self.queue_source == "google" and (not self.reflections_thread or not self.reflections_thread.is_alive()):
                def update_report(run):
                    with self.review_lock:
                        write_reports(self.store, run)

                self.reflections_thread = Thread(target=reflection_worker, args=(
                    self.store, self.providers, lambda: google_configuration() == "ready", update_report),
                    daemon=True, name="alamat camera reflections")
                self.reflections_thread.start()
        self.wake.set()

    def create(self, body):
        require_live_mode()
        nonce = nonce_of(body.get("requestId"))
        source = body.get("source", "google")
        provider = self.providers(source)
        area, start = selected_area(body)
        if source == "google":
            provider.check_access()
            survey_tiles(area)
        run = self.store.create(nonce, source, mapping(area), coordinate(start))
        self.wake.set()
        return self.store.snapshot(run)

    def rerun(self, previous, body):
        require_live_mode()
        nonce = nonce_of(body.get("requestId"))
        snapshot = self.store.snapshot(previous, original_gaps=True)
        if snapshot["state"] != "completed":
            raise SurveyError("survey_active", "Wait for the current survey to finish before rerunning it.", 409)
        source = snapshot["source"]
        self.providers(source).check_access()
        houses = [parsed(row["target"]) for row in self.store.houses(previous)]
        gaps, obstacles = snapshot["gaps"], self.store.obstacles(previous)
        revision = {"mode": "rerun"}
        if "mergeHouseIds" in body:
            selected = body["mergeHouseIds"]
            if (not isinstance(selected, list) or len(selected) != 2 or
                    any(type(item) is not str or not re.fullmatch(HOUSE_ID, item) for item in selected)
                    or selected[0] == selected[1]):
                raise SurveyError("invalid_merge", "Select two adjacent outlines that share a street entrance.", 422)
            indexes = [i for i, house in enumerate(houses) if house["id"] in selected]
            if len(indexes) != 2:
                raise SurveyError("invalid_merge", "The survey does not contain the two selected outlines.", 422)
            geo = SurveyGeometry(shape(snapshot["selection"]))
            originals = [houses[i] for i in indexes]
            try:
                merged, = geo.revised(originals, "merge")
            except ValueError as error:
                raise SurveyError("invalid_merge", str(error), 422) from None
            merged["derivedFrom"] = [{"run": previous, "house": home["id"],
                                      "version": home.get("outlineVersion", 1), "hasEvidence": True} for home in originals]
            merged["previousOrders"] = [i + 1 for i in indexes]
            houses = [merged if i == indexes[0] else {**home, "previousOrders": [i + 1]}
                      for i, home in enumerate(houses) if i != indexes[1]]
            revision["mergeHouseIds"] = sorted(selected)
        plan = (houses, gaps, obstacles) if houses else None
        if houses and source == "google" and "mergeHouseIds" not in body and not any(h.get("boundaryStatus") in ("roof_matched","gate_only") for h in houses):
            plan = self.recover_census_plan(previous, snapshot, houses) or plan
        reuse_verified = source == "google" and snapshot["readRound"] == 3 and "mergeHouseIds" not in body
        run = self.store.create(nonce, source, snapshot["selection"], snapshot["start"], parent=previous,
                                plan=plan, revision=revision, reuse_verified=reuse_verified)
        self.wake.set()
        return self.store.snapshot(run)

    def recover_census_plan(self, previous, snapshot, houses):
        """Recover measured gates lost during footprint reconciliation on an unedited run."""
        from house_survey_census import reviewed_plan, segments, solve_segment

        if any(home.get("derivedFrom") or home.get("outlineVersion", 1) != 1 for home in houses):
            return None
        saved = self.store.saved_census(previous)
        existing = {home["id"] for home in houses}
        witnessed = {item["id"] for result in saved.values()
                     for item in [*result["houses"], *result.get("overlapHouses", [])]}
        if not witnessed - existing:
            return None
        geo = SurveyGeometry(shape(snapshot["selection"]))
        proposals = [item for tile in self.store.tiles(previous).values() for item in tile]
        rows = segments(geo, proposals)
        if set(saved) != {row.key() for row in rows}:
            return None
        stages = []
        for row in rows:
            record = saved[row.key()]
            if "inventory" not in record or "viewIndex" not in record:
                return None
            views = []
            for view in record["viewIndex"]:
                raw = self.store.frontage_photo(previous, view["sha256"])
                if raw is None:
                    return None
                views.append({**view, "raw": raw})
            result = solve_segment(row, record["inventory"], views)
            for home in [*result["houses"], *result["overlapHouses"]]:
                home["gateBoundary"]["run"] = previous
            stages.append((row, result))
        start = snapshot["start"]
        plan = reviewed_plan(geo, start, geo.plan(proposals, start), stages)
        return plan if existing < {home["id"] for home in plan[0]} else None

    def outline_preview(self, body, namespace):
        area, start = selected_area(body)
        nonce = nonce_of(body["requestId"]) if "requestId" in body else None
        settings = self.configuration()
        demo = settings.get("demo", False)
        saved = saved_outlines(area, start, namespace, review_lookup=self.store.replay_reviews)
        manual = drawn_outlines(area, start, body["dividers"]) if body.get("dividers") else None
        run = None
        if (not demo or body.get("census") is True) and nonce and settings["google"] == "ready":
            self.providers("google").check_access()
            survey_tiles(area)
            run = self.store.create(nonce, "google", mapping(area), coordinate(start),
                                    preview=True, retry_preview=body.get("retryPreview") is True,
                                    upgrade_roofs=hasattr(self.providers("google"), "roof_candidates"))
            self.wake.set()
        return {"saved": saved, "manual": manual,
                "demo": demo_outlines(area, start, saved) if demo and body.get("census") is not True else None,
                "analysis": self.store.snapshot(run) if run else None}

    @staticmethod
    def divide_preview(body):
        area, start = selected_area(body)
        return drawn_outlines(area, start, body.get("dividers"))

    def cancel_preview(self, body):
        nonce = nonce_of(body.get("requestId"))
        return {"cancelled": False if demo_enabled() and body.get("census") is not True else self.store.cancel_preview(nonce)}

    def control(self, run, body):
        require_live_mode()
        action = body.get("action")
        if action not in ("pause", "resume"):
            raise SurveyError("unknown_action", "Choose Pause or Resume.", 400)
        self.store.control(run, action)
        self.wake.set()
        return self.store.snapshot(run)

    def recheck_house(self, run, house, body):
        require_live_mode()
        self.providers("google").check_access()
        submitted = body.get("number", "")
        number = plate_literal(submitted)
        if submitted and not number:
            raise SurveyError("invalid_number", "Enter the complete house number.", 422)
        with self.review_lock:
            self.store.queue_house_recheck(run, house, number)
        self.wake.set()
        return self.store.snapshot(run)

    def recheck_saved_gates(self, run):
        require_live_mode()
        self.providers("google").check_access()
        with self.review_lock:
            self.store.queue_saved_gate_check(run)
        self.wake.set()
        return self.store.snapshot(run)

    def verify_predictions(self, run, body):
        nonce = nonce_of(body.get("requestId"))
        require_live_mode()
        self.providers("google").check_access()
        with self.review_lock:
            self.store.queue_prediction_verification(run, nonce)
        self.wake.set()
        return self.store.snapshot(run)

    def revise(self, run, body):
        require_live_mode()
        parent = self.store.snapshot(run, original_gaps=True)
        nonce = nonce_of(body.get("requestId"))
        if parent["source"] == "google":
            self.providers("google").check_access()
        mode = body.get("mode")
        ids = body.get("houseIds")
        if mode not in ("split", "merge", "replace") or not isinstance(ids, list) or len(ids) != (2 if mode == "merge" else 1):
            raise SurveyError("invalid_revision", "Select an outline on the map to edit it.", 400)
        if any(not isinstance(key, str) or not re.fullmatch(HOUSE_ID, key) for key in ids) or len(set(ids)) != len(ids):
            raise SurveyError("invalid_revision", "Invalid outline ID.", 400)
        vertices = body.get("geometry") if mode == "replace" else body.get("line")
        revision = {"mode": mode, "houseIds": ids, "input": vertices}
        if "road" in body:
            revision["road"] = body["road"]
        previous = self.store.edit_result(nonce, run, revision)
        if previous:
            return self.store.snapshot(previous)
        if body.get("outlineEpoch", parent["outlineEpoch"]) != parent["outlineEpoch"]:
            raise SurveyError("outline_changed", "The outline has changed. Select it again.", 409)
        options = {entry["id"]: entry for entry in [*parent["houses"], *parent["gaps"]]}
        if any(key not in options for key in ids):
            raise SurveyError("unknown_house", "The outline to edit was not found.", 404)
        geo = SurveyGeometry(shape(parent["selection"]))
        items = [options[key] for key in ids]
        if any(h.get("issue") == "satellite_gap" for h in items):
            raise SurveyError("satellite_gap", "No satellite coverage is available to verify home boundaries here.", 422)
        sources = [{**h, "road": revision["road"]} for h in items] if "road" in revision else items
        revisions = geo.revised(sources, mode, vertices)
        for updated in revisions:
            if not geo.area.covers(position(updated["anchor"])):
                raise SurveyError("outside_selection", "The updated outline must stay inside the survey area.", 422)
            updated["outlineVersion"] = items[0].get("outlineVersion", 1) + 1 if mode == "replace" else 1
            updated["derivedFrom"] = [{"run": run, "house": h["id"], "version": h.get("outlineVersion", 1),
                                       "hasEvidence": not bool(h.get("issue"))} for h in items]
        others = [item for key, item in options.items() if key not in ids and item.get("issue") != "satellite_gap"]
        removed = [shape(h["geometry"]) for h in items]
        obstacles = [p for p in self.store.obstacles(run) if not any(shape(p).equals(g) for g in removed)]
        if any(geo.polygon(item).intersection(geo.polygon(other)).area > 1.0 for item in revisions for other in others):
            raise SurveyError("overlapping_outline", "The updated outline overlaps another home.", 409)
        start = parent["start"]
        if self.store.edit_pending(run, nonce, revision, parent["outlineEpoch"], revisions, obstacles, geo):
            self.wake.set()
            return self.store.snapshot(run)
        blockers = obstacles + [item["geometry"] for item in others if not item.get("issue")]
        new_run = self.store.create(nonce, parent["source"], parent["selection"], start,
                                    parent=run, plan=(geo.order(revisions, start), [], blockers),
                                    revision=revision)
        self.wake.set()
        return self.store.snapshot(new_run)

    def work(self):
        while True:
            self.wake.clear()
            try:
                if self.step():
                    continue
            except Exception:
                LOG.exception("Household survey queue unavailable")
            self.wake.wait(1.5)

    def step(self):
        if demo_enabled() and google_configuration() != "ready":
            return False
        row, owner = self.store.claim(self.queue_source)
        if row is None:
            return False
        run = row["id"]
        problem, done = None, False
        try:
            geo = SurveyGeometry(shape(parsed(row["area"])))
            phase = row["phase"]
            if phase == "report":
                with self.review_lock:
                    write_reports(self.store, run)
                done = True
            else:
                subject = None

                def dispatch(kind):
                    self.store.dispatch(run, owner, kind, house=subject)

                def camera_subject(house):
                    nonlocal subject
                    subject = house

                provider = self.providers(row["source"])(dispatch)
                if phase == "partition":
                    self.partition(row, owner, geo, provider)
                elif phase == "read" and row["adaptive_stage"] == 3:
                    self.verify_prediction_houses(run, owner, geo, provider)
                else:
                    self.process_house(row, owner, geo, provider, camera_subject)
        except Interrupted:
            pass
        except SurveyError as error:
            problem = {"code": error.code, "message": str(error)}
        except Exception:
            LOG.exception("Household survey could not checkpoint %s", run)
            problem = {"code": "checkpoint_failed", "message": "The survey could not be saved. Previous results are available."}
        self.store.release(run, owner, done=done, problem=problem)
        return True

    def verify_prediction_houses(self, run, owner, geo, provider):
        from house_survey_prediction import predictions
        from house_survey_reverse import reverse_step

        items = self.store.next_prediction_verifications(run, limit=3)
        if not items:
            if self.store.recover_prediction_reader(run, owner=owner):
                return
            self.store.finish_prediction_verification(run, owner, predictions(geo, self.store.prediction_houses(run)))
            return
        homes = {home["id"]: home for home in self.store.houses(run)}

        def check(item):
            state, proof, exhausted = reverse_step(self.store, run, owner, provider, geo, homes[item["houseId"]],
                                                    item["stage"], exclude_panos=item["excludePanos"])
            self.store.advance_prediction_verification(run, owner, item, state, proof, exhausted)

        # Each household checkpoints independently even if a neighbor loses API connectivity.
        with ThreadPoolExecutor(max_workers=len(items), thread_name_prefix="gate-check") as pool:
            work = [pool.submit(check, item) for item in items]
            for task in work:
                task.result()

    def partition(self, row, owner, geo, provider):
        run = row["id"]
        if hasattr(provider, "record_usage"):
            provider.usage_sink = lambda kind, model, usage: self.store.record_census_usage(
                run, kind, model, usage)
        tiles = self.store.tiles(run)
        for index, tile in enumerate(provider.partition(geo.area)):
            if index not in tiles:
                self.store.save_tile(run, owner, index, provider.outlines(tile))
                return
            if hasattr(provider, "census_segment") and not any(
                item.get("censusInventory") or item.get("issue") == "satellite_gap" for item in tiles[index]
            ):
                inventory = provider.street_rows(tile)
                if not any(item.get("censusInventory") for item in inventory):
                    inventory = [*inventory, {"censusInventory": 1}]
                self.store.add_tile_inventory(run, owner, index, inventory)
                return
        proposals = [item for window in tiles.values() for item in window]
        start = parsed(row["start"])
        plan = geo.plan(proposals, start)
        if hasattr(provider, "census_segment"):
            from house_survey_census import reviewed_plan, segments

            rows = segments(geo, proposals)
            results = self.store.census_queue(run, owner, rows)
            for segment in rows:
                key = segment.key()
                if results[key] is not None:
                    continue
                if hasattr(type(provider), "roof_candidates") and self.store.restore_frontage_inputs(run, owner, key):
                    return
                self.census_row(run, owner, key, segment, provider)
                return
            stages = [(segment, results[segment.key()]) for segment in rows]
            plan = reviewed_plan(geo, start, plan, stages)
            if hasattr(type(provider), "roof_candidates"):
                from house_survey_roofs import reconcile
                plan = reconcile(self.store, run, owner, provider, geo, start, proposals, plan, stages)
                if plan is not None:
                    self.store.save_roof_plan(run, owner, plan)
            else:
                self.store.plan(run, owner, plan)
            return
        if plan[1] and hasattr(provider, "review_frontage"):
            from house_survey_frontage import replace_reviewed_rows, rows_to_review

            cached = self.store.frontage_checks(run)
            changes = []
            for frontage in rows_to_review(geo, plan):
                key = frontage.key()
                if key not in cached:
                    targets, views = provider.review_frontage(frontage)
                    self.store.save_frontage_check(run, owner, key, targets, views)
                    return
                changes.append((frontage, cached[key]))
            plan = replace_reviewed_rows(geo, start, plan, changes)
        self.store.plan(run, owner, plan)

    def census_row(self, run, owner, key, segment, provider):
        from house_survey_census import add_frontage_observations, solve_segment, uncovered_frontages

        provider.frontage_frame = lambda pose, *, kind: self.store.census_frame(
            run, owner, pose, lambda: provider.frame(pose, kind=kind))
        reading = self.store.census_initial(run, owner, key)
        views = self.store.census_initial_views(run, owner, key) if reading is not None else None
        resumed = views is not None
        overhead = None
        try:
            if not resumed:
                views = provider.frontage_views(segment)
                overhead = provider.frontage_overhead(segment) if views else None
                reading = provider.census_segment(segment, views, overhead)
            result = solve_segment(segment, reading, views)
            if hasattr(provider, "recheck_frontage") and (overhead is not None or resumed):
                ranges = uncovered_frontages(segment, result)
                if ranges:
                    if not resumed:
                        self.store.save_census_initial(run, owner, key, reading, views)
                    try:
                        if resumed:
                            overhead = provider.frontage_overhead(segment)
                        extra = provider.recheck_frontage(segment, views, overhead, ranges) if overhead is not None else None
                    except SurveyError as error:
                        if error.code != "vision_unavailable":
                            raise
                        extra = None
                    if extra is None:
                        result.update(complete=False, reason="Identifiable gates were saved. The imagery for the remaining segments is temporarily unavailable for review.")
                    else:
                        reading = add_frontage_observations(reading, extra, ranges)
                        result = solve_segment(segment, reading, views)
        finally:
            if overhead is not None:
                overhead.close()
        # Keep the blind transcription for geometry replay without another model call.
        result["inventory"] = reading
        self.store.census_result(run, owner, key, result, views)

    def process_house(self, row, owner, geo, provider, camera_subject):
        run = row["id"]
        first = row["phase"] == "capture"
        adaptive = not first and hasattr(provider, "choose_survey_action")
        if adaptive and not row["read_round"]:
            self.store.begin_rounds(run, owner)
            return
        houses = self.store.houses(run)
        checkpoint = "capture_done" if first else "gate_result" if adaptive and row["read_round"] == 1 else "read_done"
        home = next((house for house in houses if not house[checkpoint]), None)
        if home is None:
            if adaptive and hasattr(provider, "reconcile_gate_views") and self.check_next_gate_pair(
                    run, owner, geo, provider, houses, row["read_round"]):
                return
            if adaptive and row["read_round"] == 1:
                self.store.begin_second_round(run, owner)
                return
            if adaptive and row["adaptive_stage"] < 2 and self.store.revisit_with_lessons(run, owner):
                return
            if adaptive:
                from house_survey_prediction import predictions

                self.store.finish_predictions(run, owner, predictions(geo, self.store.prediction_houses(run)))
                return
            self.store.phase(run, owner, "read" if first else "report")
            return
        camera_subject(home["id"])
        target = parsed(home["target"])
        if hasattr(provider, "camera_event_sink"):
            provider.camera_event_sink = lambda call_id, kind, detail: self.store.record_camera_event(
                run, owner, home["id"], call_id, kind, detail)
        if hasattr(type(provider), "record_usage"):
            provider.usage_sink = lambda kind, model, usage: self.store.record_house_usage(
                run, owner, home["id"], kind, model, usage
            )
        neighbors = [parsed(other["target"]) for other in houses if other["id"] != home["id"]]
        blockers = geo.camera_blockers(target, parsed(row["obstacles"]), neighbors)
        if first:
            self.first_photo(run, owner, provider, geo, target, blockers)
        elif adaptive:
            from house_survey_search import HouseInspection

            HouseInspection(self.store, run, owner, provider, geo, target, blockers, home, row["read_round"]).step()
        else:
            self.read_house(run, owner, provider, geo, target, blockers, parsed(home["entrance"]), row["attempt_limit"])

    def check_next_gate_pair(self, run, owner, geo, provider, houses, read_round):
        from house_survey_gate_resolution import duplicate_gate_pairs, reconcile_gate_pair

        for first, second in duplicate_gate_pairs(self.store, run, houses):
            homes = (first, second)
            evidence = [(home["id"], parsed(home["target"]).get("outlineVersion", 1),
                         [shot["digest"] for shot in self.store.house_shots(run, home["id"]) if shot["digest"]])
                        for home in homes]
            fingerprint = sha256(encode(evidence).encode()).hexdigest()
            gate = parsed(first["gate_result"]) or {}
            if gate.get("pairChecks", {}).get(second["id"], {}).get("input") == fingerprint:
                continue
            blockers = [geo.local(shape(item)) for item in self.store.obstacles(run)]
            updates = reconcile_gate_pair(self.store, run, provider, geo, first, second, blockers)
            self.store.save_gate_pair(run, owner, homes, fingerprint, updates, first_round=read_round == 1)
            return True
        return False

    @staticmethod
    def tagged(pose, target, role):
        return {**pose, "role": role, "aim": pose.get("aim", target["anchor"])}

    @staticmethod
    def direct_entrance(provider, geo, target, stops, role, blockers):
        observations = observe_entrance(provider, geo, target, stops, role, lambda pose: frame_context(geo, target, pose))
        return provider.direct_camera(observations, role, lambda pose, box: geo.opening(target, pose, box, role, blockers))

    def direct_plate(self, run, provider, geo, target, pose, filename, digest, box, surface, stops, blockers):
        raw = self.store.photo(run, filename, digest=digest)
        if raw is None:
            raise SurveyError("missing_evidence", "The original photo is missing or has changed. Restore it from the archive.", 409)
        frame = filename.rsplit(".", 1)[-1], raw
        observations, belongs = observe_plate(provider, geo, target, pose, frame, box, surface, stops, blockers)
        return provider.direct_camera(observations, "plate", belongs), raw, belongs

    @staticmethod
    def read_closeup(provider, raw, box, surface, reference=None):
        if reference is None:
            return provider.focused_plate(raw, box, surface)
        source_raw, source_box = reference
        with open_frame(source_raw, native=True) as source:
            crop, _ = focused_pixels(source, source_box, padding=1.25)
        with crop:
            return provider.focused_plate(raw, box, surface, reference=crop)

    def save_attempt(self, run, owner, target, attempt, role, pose, search, reason, trigger, chosen=None, model=None):
        if chosen:
            pose = chosen.pose
            search = {**search, "directedBy": model, "subjectBox": chosen.focus}
        self.store.prepare_shot(run, owner, target["id"], attempt, role, self.tagged(pose, target, role) if pose else None,
                                search, reason, version=target.get("outlineVersion", 1), trigger=trigger)
        if chosen:
            self.store.save_photo(run, owner, target["id"], attempt, *chosen.frame)

    def first_photo(self, run, owner, provider, geo, target, blockers):
        house = target["id"]
        shots = self.store.house_shots(run, house)
        if not shots:
            exterior = hasattr(provider, "choose_survey_action")
            surface = "gate" if exterior else "door"
            role = "exterior" if exterior else "door"
            samples = geo.stations(target, role=surface, include_oblique=exterior)
            boundary = target.get("gateBoundary") or {}
            witnesses = {}
            if exterior and boundary.get("run"):
                for view in boundary.get("views", []):
                    if (view.get("leftPost") and view.get("rightPost") and view.get("pose")
                            and self.store.frontage_photo(boundary["run"], view["sha256"]) is not None):
                        witnesses.setdefault(view["pose"]["pano"], view)
            stops = find_stops(provider, samples, [v["pose"] for v in witnesses.values()])
            allowed, rejected = geo.camera_search(target, stops, blockers, role=surface,
                                                  include_oblique=exterior, witnessed_gates=witnesses)
            if exterior:
                allowed.sort(key=lambda stop: (stop["pano"] not in witnesses,
                                               geo.shot(target, stop, surface)["viewAngle"] != "frontal"))
            directed = not exterior and hasattr(provider, "direct_camera")
            chosen = self.direct_entrance(provider, geo, target, allowed, "door", blockers) if directed else None
            pose = geo.shot(target, allowed[0], surface) if allowed and not directed else None
            gate_box = None
            gate_reference = None
            lessons = []
            if exterior and pose:
                pose = {**pose, "fov": max(67, pose["fov"])}
                if hasattr(provider, "compose_exterior"):
                    from house_survey_camera import CameraView

                    previews = []
                    for stop in allowed[:2]:
                        wide = {**geo.shot(target, stop, surface), "fov": 102, "role": "exterior"}
                        if frame := provider.frame(wide, kind="camera_preview"):
                            context = frame_context(geo, target, wide, scale=1000)
                            if boundary.get("cue"):
                                context += f" The target entrance is described as: {boundary['cue']}."
                            witness = witnesses.get(stop["pano"])
                            if witness and (span := measured_gate_frame(witness, wide)):
                                context += (f" Its two observed posts bound x={span[0]:.0f} to {span[2]:.0f} "
                                            "on this 0–1000 image. Center only this opening.")
                            previews.append(CameraView(wide, frame, context))

                    def can_aim(station, box):
                        witness = witnesses.get(station["pano"])
                        return (geo.opening(target, station, box, "gate", blockers)
                                and (not witness or matches_gate_span(box, measured_gate_frame(witness, station))))

                    if previews and hasattr(provider, "compose_learned_exterior"):
                        from house_survey_lessons import camera_guidance

                        lessons = camera_guidance(self.store, run, house, "first_exterior")
                        framing = provider.compose_learned_exterior(previews, can_aim, lessons)
                    else:
                        framing = provider.compose_exterior(previews, can_aim)
                    if framing:
                        pose, gate_box = framing
                for stop in allowed:
                    witness = witnesses.get(stop["pano"])
                    if not witness:
                        continue
                    same = pose["pano"] == stop["pano"]
                    framed = frame_measured_gate(witness, pose if same else geo.shot(target, stop, surface),
                                                 gate_box if same else None)
                    if framed and geo.opening(target, *framed, "gate", blockers):
                        pose, gate_box = framed
                        gate_reference = {"run": boundary["run"], "sha256": witness["sha256"],
                                          "leftPost": witness["leftPost"], "rightPost": witness["rightPost"],
                                          "photoPosts": photo_gate_posts(witness, pose)}
                        break
            reason = None if pose or chosen else "no_station" if stops or not samples else "no_coverage"
            self.save_attempt(run, owner, target, 1, role, pose,
                              {"samples": samples, "stops": stops, "cameras": allowed, "rejected": rejected,
                               **({"captureSource": "native", "requestedSource": "native", "gateBox": gate_box,
                                   "gateReference": gate_reference, "cameraLessonIds": [item["id"] for item in lessons],
                                   "directedBy": provider.vision_model if gate_box else None} if exterior else {})},
                              reason, "first_pass", chosen, getattr(provider, "vision_model", None))
            shots = self.store.house_shots(run, house)
        shot, visible, _ = self.capture(run, owner, provider, geo, target, shots[0])
        entrance = opening_record(geo, target, shot, visible, None, blockers)
        self.store.finish_capture(run, owner, house, entrance)

    def capture(self, run, owner, provider, geo, target, shot):
        house, number = target["id"], shot["seq"]
        pose = parsed(shot["pose"])
        if shot["state"] == "planned":
            source = (parsed(shot["search"]) or {}).get("captureSource")
            frame = self.store.recovered_photo(run, house, number)
            if not frame and source == "native":
                frame = provider.native_frame(pose)
                if not frame:
                    source = "static_fallback"
            if not frame:
                frame = provider.frame(pose)
            extension, raw = frame if frame else (None, None)
            self.store.save_photo(run, owner, house, number, extension, raw, capture_source=source)
            shot = self.store.house_shots(run, house)[number - 1]
        if shot["state"] != "captured":
            return shot, {}, None
        raw = self.store.photo(run, shot["filename"], digest=shot["digest"])
        if raw is None:
            raise SurveyError("missing_evidence", "The original photo is missing or has changed. Restore it from the archive.", 409)
        visible = parsed(shot["openings"])
        if visible is None and shot["role"] != "detail":
            if shot["role"] == "exterior":
                gate = image_box((parsed(shot["search"]) or {}).get("gateBox"))
                visible = {"gate": gate, "door": None, "targetVisible": bool(gate)}
            else:
                visible = provider.openings(raw, frame_context(geo, target, pose))
            self.store.save_openings(run, owner, house, number, visible)
        return shot, visible or {}, raw

    def read_house(self, run, owner, provider, geo, target, blockers, entrance, limit):
        house = target["id"]
        shots = self.store.house_shots(run, house)
        tried = []
        for shot in shots:
            read = parsed(shot["reading"])
            if read is None:
                shot, visible, raw = self.capture(run, owner, provider, geo, target, shot)
                if raw:
                    pose = parsed(shot["pose"])
                    plan = parsed(shot["search"]) or {}
                    if shot["role"] == "door" and not checked_opening(geo, target, "door", pose, visible, blockers):
                        read = {"reason": "occluded" if visible.get("targetVisible") else "ambiguous",
                                "literal": None, "box": None, "checkedOpening": None}
                    elif shot["role"] == "detail" and (focus := plan.get("subjectBox")):
                        origin = shots[plan["basedOn"] - 1]
                        reference = None
                        if parsed(origin["pose"])["pano"] != pose["pano"]:
                            source = self.store.photo(run, origin["filename"], digest=origin["digest"])
                            if source is None:
                                raise SurveyError("missing_evidence", "The first photo showing the number is missing. It is needed to check which home the number belongs to.", 409)
                            reference = source, parsed(origin["reading"])["box"]
                        data, _ = self.read_closeup(provider, raw, focus, plan["surface"], reference)
                        read = assess(geo, target, shot, data, blockers, visible)
                    else:
                        data = provider.read(raw, frame_context(geo, target, pose))
                        read = assess(geo, target, shot, data, blockers, visible)
                else:
                    read = {"reason": shot["state"], "literal": None, "box": None}
                self.store.save_reading(run, owner, house, shot["seq"], read)
            else:
                visible = parsed(shot["openings"]) or {}
                if "checkedOpening" not in read:
                    checked = checked_opening(geo, target, shot["role"], parsed(shot["pose"]), visible, blockers)
                    read = {**read, "checkedOpening": checked}
            entrance = opening_record(geo, target, shot, visible, entrance, blockers)
            tried.append((shot, read))
            if read["reason"] == "confirmed":
                self.store.finish_reading(run, owner, house, {"plate": read["literal"], "reason": "confirmed",
                                          "attempt": shot["seq"], "box": read["box"]}, entrance)
                return

        last, _ = tried[-1]
        station = parsed(last["pose"])
        search = parsed(shots[0]["search"]) or {}
        saved_stops = search.get("stops", search.get("cameras", []))
        alternatives, _ = geo.camera_search(target, saved_stops, blockers)

        gate_options = None

        def gates(first_door):
            nonlocal gate_options
            if gate_options is not None:
                return gate_options
            samples = [sample for sample in geo.stations(target, role="gate") if sample not in search.get("samples", [])]
            stops = find_stops(provider, samples, saved_stops)
            gate_options = geo.gate_cameras(target, stops, blockers, first_pose=first_door)
            return gate_options

        directed = hasattr(provider, "direct_camera")
        followup = self.followup(geo, target, tried, station, alternatives, gate_search=gates, limit=limit, directed=directed)
        if followup:
            role, pose, basis, reason = followup
            follow_search, chosen = {"basedOn": basis}, None
            if directed:
                if role == "detail":
                    origin, reading = next(item for item in tried if item[0]["seq"] == basis)
                    surface = reading["surface"]
                    chosen, _, _ = self.direct_plate(run, provider, geo, target, parsed(origin["pose"]),
                                                     origin["filename"], origin["digest"], reading["box"], surface,
                                                     saved_stops, blockers)
                    follow_search["surface"] = surface
                else:
                    surface = "door" if role == "door" else "gate"
                    used = {old_pose["pano"] for old, _ in tried if (old_pose := parsed(old["pose"])) and
                            (old["role"] in (surface, "alternate") or old["state"] == "no_image")}
                    common = alternatives if surface == "door" else gate_options or []
                    options = [stop for stop in common if stop["pano"] not in used]
                    chosen = self.direct_entrance(provider, geo, target, options, surface, blockers)
                pose = None
            self.save_attempt(run, owner, target, last["seq"] + 1, role, pose, follow_search,
                              None if pose or chosen else "no_station", reason, chosen, getattr(provider, "vision_model", None))
            return
        shot, read = min(tried, key=lambda entry: REASON_PRIORITY.index(entry[1]["reason"]))
        reason = read["reason"]
        clear = {result.get("checkedOpening"): (frame, result) for frame, result in tried
                 if result["reason"] == "not_visible" and not result.get("box")}
        if {"door", "gate"}.issubset(clear) and not any(result.get("belongs") and result.get("box") for _, result in tried):
            shot, read = clear["gate"]
            reason = "possible_no_plate"
        elif reason == "not_visible":
            reason = "incomplete_views"
        self.store.finish_reading(run, owner, house, {"plate": None, "reason": reason, "attempt": shot["seq"],
                                  "box": read["box"], "candidate": read["literal"]}, entrance)

    @staticmethod
    def followup(geo, target, tried, station, alternatives, *, gate_search=None, limit=ATTEMPTS, directed=False):
        if len(tried) >= limit:
            return None
        latest_shot, latest = tried[-1]
        poses = [parsed(shot["pose"]) for shot, _ in tried]
        used = {pose_id(pose) for pose in poses if pose}
        roles = [shot["role"] if "role" in shot.keys() else "door" if shot["seq"] == 1 else "gate" for shot, _ in tried]
        first_door = next((pose for pose, role in zip(poses, roles, strict=True) if pose and role == "door"), None)

        def next_door():
            return next((geo.shot(target, other, "door") for other in alternatives
                         if all(other["pano"] != pose["pano"] for pose in poses if pose)), None)

        def next_gate():
            stops = gate_search(first_door) if gate_search else ([station] if station else [])
            used_gate_panos = {pose["pano"] for pose, role in zip(poses, roles, strict=True)
                              if pose and role in ("gate", "alternate")}
            unavailable = {pose["pano"] for pose, (shot, _) in zip(poses, tried, strict=True)
                           if pose and shot["state"] == "no_image"}
            for stop in stops:
                if stop["pano"] in used_gate_panos or stop["pano"] in unavailable:
                    continue
                gate = geo.shot(target, stop, "gate")
                if pose_id(gate) not in used:
                    return gate
            return None

        def next_detail():
            if "detail" in roles:
                return None
            for original, read in reversed(tried):
                if read.get("box") and read.get("belongs") and read["reason"] in ("unreadable", "ambiguous"):
                    source = parsed(original["pose"])
                    detail = source if directed else detail_pose(source, read["box"])
                    if detail and (directed or pose_id(detail) not in used):
                        return "detail", detail, original["seq"], read["reason"]
            return None

        if directed and (detail := next_detail()):
            return detail

        if not {"gate", "alternate"}.intersection(roles):
            needs_door = not any(result.get("checkedOpening") == "door" and result["reason"] != "wrong_house"
                                 for _, result in tried)
            door = next_door() if needs_door else None
            if door and len(tried) + 1 < limit:
                return "door", door, latest_shot["seq"], latest["reason"]
            if gate := next_gate():
                return "gate", gate, latest_shot["seq"], latest["reason"]
            return ("door", door, latest_shot["seq"], latest["reason"]) if door else None

        if not directed and (detail := next_detail()):
            return detail
        if latest["reason"] in ("occluded", "wrong_house", "unreadable", "ambiguous", "no_image") and (gate := next_gate()):
            return "alternate", gate, latest_shot["seq"], latest["reason"]
        return None

    def zoom_plate(self, run, house_id, attempt):
        with self.review_lock:
            snapshot = self.store.snapshot(run)
            house = next((item for item in snapshot["houses"] if item["id"] == house_id), None)
            if not house:
                raise SurveyError("unknown_house", "Evidence for this home was not found.", 404)
            if snapshot["state"] != "completed":
                raise SurveyError("survey_active", "Wait for the survey to finish before rechecking photos.", 409)
            shot = next((item for item in house["shots"] if item["attempt"] == attempt and item["filename"]), None)
            original = (shot or {}).get("reading") or {}
            if original.get("zoom", {}).get("reason") == "confirmed":
                return snapshot
            box, surface = image_box(original.get("box")), original.get("surface")
            from house_survey_gate_resolution import registered_gatepost

            suspect = shot and shot["pose"] and box and (
                original.get("reason") in ("wrong_house", "partial_plate") or original.get("gatepostCheck"))
            registration = registered_gatepost(house, shot["pose"], box) if suspect else None
            if suspect and registration:
                return self.review_suspect_photo(run, snapshot, house, shot, box, registration)
            gate = (house.get("gateResult") or {}).get("gateResolution") or {}
            if shot and gate.get("status") == "distinct" and gate.get("sourceDigest"):
                result = self.recheck_gate_photo(run, snapshot, house, shot, gate)
                if result is not None:
                    return result
            if suspect:
                return self.review_suspect_photo(run, snapshot, house, shot, box, None)
            if not shot or not shot["pose"] or not original.get("belongs") or not box or surface not in ("door", "gate"):
                raise SurveyError("no_plate_region", "This photo has no marked house number for this home.", 422)
            provider = self.providers(snapshot["source"])(lambda _kind: None)
            geo = SurveyGeometry(shape(snapshot["selection"]))
            blockers = geo.camera_blockers(house, self.store.obstacles(run),
                                           (item for item in snapshot["houses"] if item["id"] != house_id))
            stops = (house["shots"][0]["search"] or {}).get("stops", [])
            chosen, raw, belongs = self.direct_plate(run, provider, geo, house, shot["pose"], shot["filename"],
                                                    shot["sha256"], box, surface, stops, blockers)
            record, evidence = {"reason": "ambiguous", "literal": None, "model": provider.vision_model}, None
            verified = detail_raw = None
            if chosen:
                reference = (raw, box) if chosen.pose["pano"] != shot["pose"]["pano"] else None
                data, evidence = self.read_closeup(provider, chosen.frame[1], chosen.focus, surface, reference)
                directed = {"role": "detail", "pose": encode(chosen.pose)}
                check = assess(geo, house, directed, data, blockers, {})
                if check["reason"] == "confirmed":
                    if (belongs(chosen.pose, check["box"]) and
                            not self.store.neighbor_has_plate(run, house_id, check["literal"])):
                        verified = {"plate": check["literal"], "reason": "confirmed", "attempt": attempt,
                                    "box": box, "surface": surface, "model": provider.vision_model,
                                    "source": "zoom", "readsAgreed": True, "ownershipVerified": True}
                    else:
                        check["reason"] = "wrong_house"
                record.update(check, pose=chosen.pose, focus=chosen.focus)
                if chosen.frame[1] != raw:
                    detail_raw = chosen.frame[1]
                    record["detail"] = {"pose": chosen.pose, "box": check["box"]}
            self.store.save_zoom(run, house_id, attempt, record, evidence, verified_result=verified, detail_frame=detail_raw)
            if verified and snapshot["readRound"] == 3:
                self.refresh_completed_predictions(run, snapshot["selection"])
            write_reports(self.store, run)
            return self.store.snapshot(run)

    def review_suspect_photo(self, run, snapshot, house, shot, box, registration):
        from house_survey_gate_resolution import native_gatepost_detail, read_suspect_marker
        from house_survey_google import compare_literal

        raw = self.store.photo(run, shot["filename"], digest=shot["sha256"])
        if raw is None:
            raise SurveyError("missing_evidence", "The original Street View photo is missing or has changed.", 409)
        overview = None
        if not registration and verified_prefix((shot["reading"] or {}).get("zoom")):
            for reference in house["shots"]:
                gate = image_box((reference["search"] or {}).get("gateBox"))
                if reference["role"] != "exterior" or not gate or not reference["filename"]:
                    continue
                if ref_raw := self.store.photo(run, reference["filename"], digest=reference["sha256"]):
                    overview = (ref_raw, f"The designated gate is at {gate} on a 0–1000 scale in this exterior. "
                                          "Match the fixed marker to the posts, wall and driveway of that gate.")
                    break
        provider = self.providers(snapshot["source"])(lambda kind: self.store.dispatch_saved_review(run, kind))
        check, crop = read_suspect_marker(self.store, provider, raw, box, registration, shot["pose"], overview=overview)
        detail_raw = None
        if check["reason"] == "unreadable" and registration and shot["pose"]["fov"] > 18:
            detail = native_gatepost_detail(self.store, provider, house, shot, raw, box, registration)
            if detail:
                check, crop, detail_raw = detail
        result = corrected = None
        if check["reason"] == "partial_plate":
            corrected = {**shot["reading"], "reason": "partial_plate", "belongs": True, "literal": None,
                         "visiblePrefix": check["visiblePrefix"], "surface": check["surface"], "box": check["box"]}
            result = {**check, "plate": None, "attempt": shot["attempt"]}
        if check["reason"] == "confirmed":
            literal = check["literal"]
            current = house["effective"]["plate"] or (house.get("result") or {}).get("plate")
            if ((current and compare_literal(current) != compare_literal(literal))
                    or self.store.neighbor_has_plate(run, house["id"], literal)):
                check.update(reason="ambiguous", candidate=literal, literal=None, ownershipVerified=False)
            else:
                previous = shot["reading"] or {}
                corrected = {**previous, "previous": {key: previous[key] for key in ("reason", "box", "surface")
                                                       if key in previous},
                             "reason": "confirmed", "belongs": True, "literal": literal, "box": check["box"],
                             "mount": check["mount"], "surface": check["surface"], "streetMarking": check["streetMarking"]}
                result = {**check, "plate": literal, "attempt": shot["attempt"],
                          "captureSource": (shot["search"] or {}).get("captureSource", "static")}
        self.store.save_zoom(run, house["id"], shot["attempt"], check, crop,
                             corrected_reading=corrected, verified_result=result, detail_frame=detail_raw)
        if result and snapshot["readRound"] == 3:
            self.refresh_completed_predictions(run, snapshot["selection"])
        write_reports(self.store, run)
        return self.store.snapshot(run)

    def recheck_gate_photo(self, run, snapshot, house, shot, gate):
        from house_survey_camera import project_box
        from house_survey_gate_resolution import read_fixed_sign
        from house_survey_google import compare_literal

        reference = next((s for s in house["shots"] if s["sha256"] == gate["sourceDigest"]
                          and s["attempt"] == gate["attempt"]), None)
        if not reference or not reference["pose"] or not shot["pose"] or reference["pose"]["pano"] != shot["pose"]["pano"]:
            return None
        region = project_box(reference["pose"], gate["gateBox"], shot["pose"], visible_part=True)
        if not region:
            return None
        frames = self.store.house_shots(run, house["id"])
        row = next(s for s in frames if s["seq"] == shot["attempt"])
        raw = self.store.photo(run, shot["filename"], digest=shot["sha256"])
        ref_raw = self.store.photo(run, reference["filename"], digest=reference["sha256"])
        if raw is None or ref_raw is None:
            raise SurveyError("missing_evidence", "The original Street View photo is missing or has changed.", 409)
        provider = self.providers(snapshot["source"])(lambda kind: self.store.dispatch_saved_review(run, kind))
        checked = read_fixed_sign(provider, {"shot": row, "raw": raw}, region, gate["cue"], {"raw": ref_raw}, gate["gateBox"])
        reason = "no_verified_plate"
        if checked:
            verified, reading, crop = checked
            literal = compare_literal(verified["plate"])
            other_orders = set(gate["pairOrders"]) - {house["order"]}
            conflict = any(h["effective"]["plate"] and compare_literal(h["effective"]["plate"]) == literal
                           for h in snapshot["houses"] if h["order"] in other_orders)
            current = house["effective"]["plate"] or (house.get("result") or {}).get("plate")
            if not conflict and (not current or compare_literal(current) == literal):
                self.store.save_zoom(run, house["id"], shot["attempt"], {**verified, "literal": verified["plate"]}, crop,
                                     corrected_reading=reading, verified_result=verified)
                if not current:
                    self.refresh_completed_predictions(run, snapshot["selection"])
                write_reports(self.store, run)
                return self.store.snapshot(run)
            reason = "ambiguous"
        self.store.save_zoom(run, house["id"], shot["attempt"], {"reason": reason, "literal": None,
                             "model": provider.vision_model}, None)
        write_reports(self.store, run)
        return self.store.snapshot(run)

    def refresh_completed_predictions(self, run, selection):
        from house_survey_prediction import predictions

        geo = SurveyGeometry(shape(selection))
        self.store.update_completed_predictions(run, predictions(geo, self.store.prediction_houses(run)))

    def review(self, run, house_id, body):
        with self.review_lock:
            snapshot = self.store.snapshot(run)
            house = next((item for item in snapshot["houses"] if item["id"] == house_id), None)
            if house is None:
                raise SurveyError("unknown_house", "Evidence for this home was not found.", 404)
            action = body.get("action")
            if action not in ("correct", "corrected", "rejected", "unreadable", "located"):
                raise SurveyError("invalid_review", "Select a valid review result.", 400)
            note = body.get("note", "")
            if not isinstance(note, str) or len(note) > 1000:
                raise SurveyError("invalid_review", "Review notes can contain up to 1,000 characters.", 400)
            result = house["result"] or {}
            prior_plate = next((r for r in reversed(house["reviews"]) if r["action"] != "located"), None)
            literal = house["effective"]["plate"] if action == "correct" else plate_literal(body.get("literal")) if action == "corrected" else None
            attempt = (prior_plate or result).get("attempt") if action == "correct" else body.get("attempt")
            shot = next((item for item in house["shots"] if item["attempt"] == attempt and item["filename"]), None)
            if action in ("correct", "corrected") and (not literal or shot is None):
                raise SurveyError("invalid_review", "Confirming a number requires the complete number and an original photo of this home.", 422)
            if action == "located" and (body.get("point") is None or shot is None):
                raise SurveyError("invalid_review", "Mark this home's arrival point and select the matching photo to correct the entrance.", 422)
            reason = body.get("reason") if action == "unreadable" else None
            if action == "unreadable" and reason not in REASON_PRIORITY:
                raise SurveyError("invalid_review", "Select a reason why the number could not be verified.", 422)
            verified, surface = None, None
            if action in ("correct", "corrected", "located") and body.get("point") is not None:
                where = position(body["point"])
                surface = body.get("surface")
                if surface not in ("gate", "door"):
                    raise SurveyError("invalid_review", "Select a street gate or a front door without a gate.", 422)
                geo = SurveyGeometry(shape(snapshot["selection"]))
                outline, _, front, facade, _ = geo.target(house)
                edge = front if surface == "gate" else facade
                p = geo.local(where)
                if not outline.buffer(1.2).covers(p) or (edge is not None and edge.distance(p) > 4):
                    raise SurveyError("outside_house", "Mark a point near the entrance to this home.", 422)
                if surface == "door" and not ((house.get("entrance") or {}).get("gateFree") or body.get("gateFreeConfirmed") is True):
                    raise SurveyError("gate_unknown", "Confirm that there is no street gate before using the front door as the arrival point.", 422)
                if surface == "door" and (house.get("entrance") or {}).get("gate"):
                    raise SurveyError("gate_exists", "Check this home's recorded street gate.", 422)
                verified = coordinate(where)
            prior_point = next((r for r in reversed(house["reviews"]) if r.get("point")), None)
            if action in ("correct", "corrected") and not verified and house["effective"]["entranceStatus"] == "verified":
                verified, surface = prior_point["point"], prior_point["surface"]
            street, postcode = body.get("street", ""), body.get("postcode", "")
            if verified and prior_point:
                street = street or prior_point.get("street", "")
                postcode = postcode or prior_point.get("postcode", "")
            if not isinstance(street, str) or len(street) > 120 or not isinstance(postcode, str) or len(postcode) > 5:
                raise SurveyError("invalid_address", "Check the street name and postcode.", 400)
            expected = body.get("reviewId")
            if expected is not None and type(expected) is not int:
                raise SurveyError("invalid_review", "Invalid review version.", 400)
            review = {"action": action, "literal": literal, "attempt": shot["attempt"] if shot else None, "note": note.strip(),
                      "point": verified, "surface": surface, "street": street.strip(), "postcode": postcode.strip()}
            if reason:
                review["reason"] = reason
            if surface == "door":
                review["gateFreeConfirmed"] = True
            if verified and prior_point and body.get("point") is None:
                review["locationAttempt"] = prior_point.get("locationAttempt") or prior_point["attempt"]
            if action == "located":
                # A point-only correction can reuse only an operator's accepted number and its original photo.
                if prior_plate and prior_plate["action"] in ("correct", "corrected"):
                    review.update(literal=prior_plate["literal"], locationAttempt=shot["attempt"], attempt=prior_plate["attempt"])
            review_id = self.store.save_review(run, house_id, review, expected)
            registry = None
            if snapshot["source"] == "google" and verified and review["literal"] and street and postcode:
                from house_survey_registry import publish
                registry = publish(self.store, snapshot, house, review, review_id)
            if snapshot["readRound"] == 3:
                self.refresh_completed_predictions(run, snapshot["selection"])
            write_reports(self.store, run)
            return {"run": self.store.snapshot(run), "registry": registry}
