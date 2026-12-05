"""Local HTTP entry points for the survey workbench and generated evidence."""

import re
from functools import lru_cache
from urllib.parse import parse_qs

from address_resolver import registry_path, resolve_address
from house_survey import HOUSE_ID, RUN_ID, SurveyService
from house_survey_copy import english_archive
from house_survey_google import SurveyError, compare_literal
from house_survey_replay import outline_replay, save_outline_review, submit_outline_recheck
from house_survey_recheck import MAX_RECHECK_BODY as MAX_RECHECK_BODY
from house_survey_recorded import recorded_addresses
from house_survey_report import overview, render_household
from house_survey_store import SurveyStore, database_path, evidence_path


API = "/api/surveys"
PREVIEW = API + "/outline-preview"
RECHECK = PREVIEW + "/replay/recheck"
RUN = re.compile(rf"{API}/({RUN_ID})(?:/(houses|control|revisions|rerun|recheck-gates|verify-predictions))?")
REVIEW = re.compile(rf"{API}/({RUN_ID})/houses/({HOUSE_ID})/reviews")
HOUSE_RECHECK = re.compile(rf"{API}/({RUN_ID})/houses/({HOUSE_ID})/recheck")
SHOT_NUMBER = r"[1-9][0-9]*"
ZOOM = re.compile(rf"{API}/({RUN_ID})/houses/({HOUSE_ID})/shots/({SHOT_NUMBER})/zoom")
ARCHIVE = re.compile(rf"/survey-evidence/({RUN_ID})/(index\.html|plan\.png|houses/{HOUSE_ID}\.html|photos/{HOUSE_ID}-{SHOT_NUMBER}\.(?:jpg|png)|frontage/[0-9a-f]{{64}}|zoom/{HOUSE_ID}-{SHOT_NUMBER}-[0-9a-f]{{24}}\.png)")


@lru_cache(maxsize=1)
def service_for(database, evidence):
    return SurveyService(SurveyStore(database, evidence))


def survey_service():
    return service_for(database_path(), evidence_path())


def select_houses(run, query):
    fields = parse_qs(query, max_num_fields=12)
    plate = compare_literal(fields.get("plate", [""])[0].strip())
    reason = fields.get("reason", [""])[0].strip()
    order = fields.get("order", [""])[0].strip()
    plate_status = fields.get("plateStatus", [""])[0]
    review_status = fields.get("reviewStatus", [""])[0]
    if plate_status not in ("", "pending", "confirmed", "unresolved") or review_status not in (
            "", "pending", "reviewed", "correct", "corrected", "rejected", "located", "unreadable"):
        raise SurveyError("invalid_filter", "Invalid house number or review status.", 400)
    output = []
    for house in run["houses"]:
        result = house["effective"]
        reviewed = result["reviewStatus"]
        if ((not plate or plate == compare_literal(result["plate"])) and (not reason or reason == result["reason"])
                and (not order or order == str(house["order"])) and (not plate_status or result["plateStatus"] == plate_status)
                and (not review_status or review_status == reviewed or (review_status == "reviewed" and reviewed != "pending"))):
            output.append(house)
    return {"id": run["id"], "houses": output}


def get(path, query):
    service = survey_service()
    if path == API + "/config":
        return {**service.configuration(), "attemptLimit": service.store.attempt_limit()}
    if path == API:
        return {"surveys": service.store.recent("google")}
    if path == API + "/recorded-addresses":
        params = parse_qs(query, max_num_fields=4)
        survey = params.get('forSurvey', [None])[0]
        if survey is not None and not re.fullmatch(RUN_ID, survey):
            raise SurveyError("unknown_survey", "Invalid survey record.", 400)
        return recorded_addresses(service.store, registry_path(), for_survey=survey, confirmations_only=params.get('confirmed') == ['1'])
    if outline := re.fullmatch(rf"{API}/({RUN_ID})/outlines/({HOUSE_ID})", path):
        service.store.require_google(outline[1])
        version = parse_qs(query, max_num_fields=2).get("version", [None])[0]
        history = service.store.outlines(outline[1], outline[2], int(version) if version else None)
        if not history:
            raise SurveyError("unknown_outline", "This outline version was not found.", 404)
        return {"house": outline[2], "outlines": history}
    if archived := re.fullmatch(rf"{API}/archive/([a-zA-Z0-9_-]{{1,120}})", path):
        evidence = service.store.archived_evidence(registry_path(), archived[1])
        if evidence:
            return evidence
        raise SurveyError("not_found", "No archived survey evidence was found for this address.", 404)
    match = RUN.fullmatch(path)
    if match and match[2] in (None, "houses"):
        service.store.require_google(match[1])
        run = english_archive(service.store.snapshot(match[1]))
        return select_houses(run, query) if match[2] else run
    raise SurveyError("not_found", "Survey route not found.", 404)


def post(path, body):
    if path == API + "/address":
        if not registry_path().is_file():
            return {"status": "not_found", "reason": "no_registry"}
        return resolve_address(body, registry_path())
    replay_routes = {PREVIEW + "/replay": outline_replay, PREVIEW + "/replay/review": save_outline_review,
                     RECHECK: submit_outline_recheck}
    if replay := replay_routes.get(path):
        return replay(body, str(registry_path().resolve()), lambda: survey_service().store)
    service = survey_service()
    if path in (API, PREVIEW):
        if body.get("source", "google") != "google":
            raise SurveyError("unknown_source", "Surveys use Google Maps and Google Street View.", 400)
        if path == PREVIEW:
            return service.outline_preview(body, str(registry_path().resolve()))
        return service.create(body)
    if path == PREVIEW + "/cancel":
        return service.cancel_preview(body)
    if path == PREVIEW + "/divide":
        return service.divide_preview(body)
    if match := REVIEW.fullmatch(path):
        service.store.require_google(match[1])
        return service.review(match[1], match[2], body)
    if match := HOUSE_RECHECK.fullmatch(path):
        service.store.require_google(match[1])
        return service.recheck_house(match[1], match[2], body)
    if match := ZOOM.fullmatch(path):
        service.store.require_google(match[1])
        return service.zoom_plate(match[1], match[2], int(match[3]))
    if match := RUN.fullmatch(path):
        service.store.require_google(match[1])
        if match[2] == "control":
            return service.control(match[1], body)
        if match[2] == "revisions":
            return service.revise(match[1], body)
        if match[2] == "rerun":
            return service.rerun(match[1], body)
        if match[2] == "recheck-gates":
            return service.recheck_saved_gates(match[1])
        if match[2] == "verify-predictions":
            return service.verify_predictions(match[1], body)
    raise SurveyError("not_found", "Survey route not found.", 404)


def media(path):
    match = ARCHIVE.fullmatch(path)
    if not match:
        raise SurveyError("not_found", "Evidence file not found.", 404)
    run, filename = match.groups()
    store = survey_service().store
    store.require_google(run)
    if filename.startswith("photos/"):
        raw = store.photo(run, filename.split("/", 1)[1])
        if raw is not None:
            return raw, "image/png" if filename.endswith(".png") else "image/jpeg"
    elif filename.startswith("frontage/"):
        if raw := store.frontage_photo(run, filename.split("/", 1)[1]):
            return raw, "image/png" if raw.startswith(b"\x89PNG") else "image/jpeg"
    elif filename.startswith("zoom/"):
        if raw := store.zoom_photo(run, filename.split("/", 1)[1]):
            return raw, "image/png"
    else:
        try:
            saved = (store.evidence / run / filename).read_bytes()
        except FileNotFoundError:
            pass
        else:
            if filename == "plan.png":
                return saved, "image/png"
            if b'<html lang="zh-CN">' not in saved:
                return saved, "text/html"
            snapshot = english_archive(store.snapshot(run))
            if filename == "index.html":
                return overview(snapshot).encode(), "text/html"
            house_id = filename.removeprefix("houses/").removesuffix(".html")
            house = next((item for item in snapshot["houses"] if item["id"] == house_id), None)
            if house is not None:
                return render_household(store, snapshot, house).encode(), "text/html"
            return saved, "text/html"
    raise SurveyError("not_found", "The original photo or evidence page was not found.", 404)
