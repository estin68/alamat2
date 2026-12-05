"""Local HTTP service for the alamat address PoC."""
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from hmac import compare_digest
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from shapely.geometry import Polygon, box, shape

from address_checker import CHECK_ROUTE, check_address
from address_country import CountryScopeError
from address_photo_evidence import ROUTE as ADDRESS_PHOTO_ROUTE, VIEW_ROUTE as ADDRESS_PHOTO_VIEW_ROUTE
from address_locations import locate_houses, road_bounds
from address_resolver import ROUTE, registry_path, resolve_address
from alamat_codes import (
    BetaAdmissionError, ClaimConflict, InvalidAlamatCode, Unavailable, approve_checkout, claim_photo, claim_preview,
    confirm_invite, redeem_checkout, request_status, saved_address, start_request, submit_entrance_evidence, update_delivery_details,
)
from checkout_access import allow_checkout_request, checkout_site, google_budget, positive_limit, retry_after
from entrance_media import ROUTE as ENTRANCE_MEDIA_ROUTE
from entrance_review import EVIDENCE_MAX_BODY, EntranceEvidenceError
from facade_transcription import blind_transcribe
from house_number_vision import VisionError, VisionKeyRequired, jpeg_data, limit_number_evidence, open_photo, recognize_house_numbers
from investigation import ROUTE as INVESTIGATE_ROUTE
from street_entrance import PLATE_MATCH_ROUTE, ROUTE as STREET_ENTRANCE_ROUTE
from survey_ledger import SurveyActive, SurveyHeld
from street_review import API_ROUTE as REVIEW_API, PAGE_ROUTE as REVIEW_PAGE, media_folder, review_data, save_feedback
from street_survey import inventory
from map_address_photos import ROUTE as PHOTO_SEARCH_ROUTE
from frontage_partition import ROUTE as FRONTAGE_PARTITION_ROUTE, PartitionError
from house_survey_google import SurveyError
import house_survey_http
from house_survey_copy import english_archive
from map_range import ROUTE as MAP_RANGE_ROUTE, satellite_selection
from map_address_registry import (
    ROUTE as MAP_VERIFY_ROUTE, SAVED_ENTRANCE_ROUTE, SAVED_ROUTE, list_map_addresses, saved_map_entrance,
)

PORT = int(os.environ.get("ALAMAT_ADDRESS_PORT", "8101"))
DEFAULT_MAX_BODY = 4096
MAX_BODY = 12_000_000
LOG = logging.getLogger(__name__)
CHECKOUT_SCRIPT = "/v1/checkout.v1.js"
CHECKOUT_ROUTE = re.compile(r"/v1/checkout/([A-Za-z0-9_-]{1,64})/(check|alamat/start|alamat/redeem)")
CLAIM_ROUTE = re.compile(r"/v1/claim/(preview|start|status|confirm|approve|entrance-evidence|delivery-details)")
SURVEY_PHOTO_PAGE = re.compile(r"/alamat/survey-photo/gs-[a-f0-9]{32}/[a-f0-9]{20}\.html")
SURVEY_PHOTO_BATCH_PAGE = re.compile(r"/alamat/survey-photo-batch/gs-[a-f0-9]{32}\.html")
HOUSEHOLD_RECORD_PAGE = re.compile(r"/alamat/survey-household/[a-f0-9]{20}\.html")
SURVEY_SELECTION_MAP = re.compile(r"/alamat/survey-photo-batch/(gs-[a-f0-9]{32})-map\.png")
CLAIM_ASSETS = {
    CHECKOUT_SCRIPT: ("checkout.v1.js", "text/javascript"),
    "/": ("alamat-home.html", "text/html"),
    "/merchants": ("alamat-merchants.html", "text/html"),
    "/alamat/beta.css": ("alamat-beta.css", "text/css"),
    "/alamat/beta.js": ("alamat-beta.js", "text/javascript"),
    "/alamat/entrance-preview.js": ("alamat-entrance-preview.js", "text/javascript"),
    "/alamat/entrance-review.js": ("alamat-entrance-review.js", "text/javascript"),
    "/alamat/gates.webp": ("alamat-gates.webp", "image/webp"),
    "/alamat/gates-night.webp": ("alamat-gates-night.webp", "image/webp"),
    "/alamat/scan-mark.webp": ("alamat-scan-mark.webp", "image/webp"),
    "/alamat/address": ("alamat-address.html", "text/html"),
    "/alamat/address.js": ("alamat-address.js", "text/javascript"),
    "/alamat/street-review.js": ("street_review.js", "text/javascript"),
    "/alamat/survey-photo.js": ("survey_photo.js", "text/javascript"),
    "/alamat/survey-photo-info.js": ("survey_photo_info.js", "text/javascript"),
    "/alamat/survey-photo-batch.js": ("survey_photo_batch.js", "text/javascript"),
}
RESIDENT_COOKIE = "alamat_resident"


def overture_features(bounds, kind):
    """Historical selections can only read the bundled archive."""
    return []


def selection_features(bounds, layer):
    """Use the bundled map when it covers the entire query, including the frontage search margin."""
    query = box(*bounds)
    _, _, _, boundary, features = inventory()
    if not boundary.covers(query):
        return overture_features(bounds, layer)

    kind = "building_outline" if layer == "building" else "road"
    nearby = [feature for feature in features if feature["properties"]["kind"] == kind
              and query.intersects(shape(feature["geometry"]))]
    if layer == "building":
        return nearby
    return [{**feature, "properties": {**feature["properties"], "subtype": "road",
                                       "names": {"primary": feature["properties"]["name"] or ""}}}
            for feature in nearby]


def selection_polygon(payload):
    try:
        rings = payload["geometry"]["coordinates"]
        ring, = rings
        if not 4 <= len(ring) <= 1001 or ring[0] != ring[-1]:
            raise ValueError
        for lng, lat in ring:
            if type(lng) not in (int, float) or type(lat) not in (int, float) or not (-180 <= lng <= 180 and -90 <= lat <= 90):
                raise ValueError
        area = Polygon(ring)
        if payload["geometry"]["type"] != "Polygon" or not area.is_valid or area.is_empty:
            raise ValueError
    except (ValueError, TypeError, KeyError, AttributeError):
        raise ValueError("Draw a valid survey area first.") from None
    west, south, east, north = area.bounds
    if east - west > .02 or north - south > .02:
        raise ValueError("Draw a smaller area around one row of homes.")
    return area


def candidates(payload):
    area = selection_polygon(payload)
    satellite = satellite_selection(area)
    if satellite is not None:
        return satellite
    road_unavailable = False
    with ThreadPoolExecutor(max_workers=2) as downloads:
        building_task = downloads.submit(selection_features, area.bounds, "building")
        road_task = downloads.submit(selection_features, road_bounds(area), "segment")
        buildings = building_task.result()
        try:
            segments = road_task.result()
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as error:
            LOG.warning("Address road lookup failed: %s", type(error).__name__)
            road_unavailable = True
            segments = []
    result = locate_houses(area, buildings, segments)
    if road_unavailable:
        result["frontage"] = {"status": "unavailable"}
    elif any((feature.get("properties") or {}).get("source") == "OpenStreetMap" for feature in segments):
        result["frontage"]["source"] = "OpenStreetMap"
    return result


def read_number(payload):
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    try:
        photo = open_photo(payload.get("image"))
        if key and payload.get("profile") == "frontage":
            try:
                mark = blind_transcribe(photo, key)
            except VisionError:
                mark = None
            if mark:
                number = re.match(r"[0-9]{1,8}[A-Z]?", mark["text"])[0]
                return 200, {"number": number if mark["agrees"] else None, "candidates": [{
                    "number": number, "literal": mark["text"], "alternate": None,
                    "surface": mark["surface"], "association": "uncertain", "role": "address_mark",
                    "readFromCrop": mark["agrees"], "source": "facade_transcription",
                    "image": jpeg_data(mark["crop"], 720),
                }]}
        result = recognize_house_numbers(photo, key)
        return 200, limit_number_evidence(result)
    except VisionKeyRequired as error:
        return 503, {"error": str(error)}
    except VisionError as error:
        return 502, {"error": str(error)}


LOCAL_ADDRESS_ROUTES = {
    SAVED_ROUTE: (lambda data: list_map_addresses(data, registry_path()), DEFAULT_MAX_BODY),
    SAVED_ENTRANCE_ROUTE: (lambda data: saved_map_entrance(data, registry_path()), DEFAULT_MAX_BODY),
}
RETIRED_SURVEY_ROUTES = {INVESTIGATE_ROUTE, MAP_RANGE_ROUTE, FRONTAGE_PARTITION_ROUTE, ADDRESS_PHOTO_VIEW_ROUTE,
                         STREET_ENTRANCE_ROUTE, PLATE_MATCH_ROUTE, PHOTO_SEARCH_ROUTE, MAP_VERIFY_ROUTE, ADDRESS_PHOTO_ROUTE,
                         "/api/addresses/read-number",
                         "/api/addresses/candidates", "/api/addresses/read-street-frame"}


def retired_survey(_):
    raise SurveyError("survey_replaced", "Map surveys have moved to the house survey workbench.", 410)


class Handler(BaseHTTPRequestHandler):
    checkout_origin = None
    resident_cookie = None

    def cors_headers(self):
        if self.checkout_origin:
            self.send_header("Access-Control-Allow-Origin", self.checkout_origin)
            self.send_header("Vary", "Origin")

    def respond(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.cors_headers()
        if self.resident_cookie:
            self.send_header("Set-Cookie", self.resident_cookie)
        if status == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        if status == 429:
            self.send_header("Retry-After", str(retry_after()))
            if self.checkout_origin:
                self.send_header("Access-Control-Expose-Headers", "Retry-After")
        # The embed aborts stale lookups when the user edits the address.
        with suppress(BrokenPipeError, ConnectionResetError):
            self.end_headers()
            self.wfile.write(body)

    def authorized(self):
        allowed_tokens = os.environ.get("ALAMAT_RESOLVER_TOKENS", "").split(",")
        allowed_tokens = [token.strip().encode() for token in allowed_tokens if token.strip()]
        if not allowed_tokens:
            self.resolver_error(503, "service_unavailable", "Resolver access is not configured.")
            return False
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not any(compare_digest(token.encode(), key) for key in allowed_tokens):
            self.resolver_error(401, "unauthorized", "A valid bearer token is required.")
            return False
        return True

    def json_object(self, length):
        try:
            payload = json.loads(self.rfile.read(length))
        except (ValueError, RecursionError):
            raise ValueError("Invalid request format.") from None
        if not isinstance(payload, dict):
            raise ValueError("Invalid request format.")
        return payload

    def address_request(self, action, *, max_body=DEFAULT_MAX_BODY):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0:
            self.resolver_error(400, "invalid_request", "Send a JSON request body.")
            return
        if length > max_body:
            self.resolver_error(413, "request_too_large", f"The request body exceeds {max_body} bytes.")
            return
        if self.headers.get_content_type() != "application/json":
            self.resolver_error(415, "unsupported_media_type", "Use application/json.")
            return
        try:
            result = action(self.json_object(length))
        except (CountryScopeError, BetaAdmissionError) as error:
            self.resolver_error(422, error.code, str(error))
            return
        except ClaimConflict as error:
            self.resolver_error(409, "claim_conflict", str(error))
            return
        except SurveyHeld as error:
            self.resolver_error(409, "global_hold", str(error))
            return
        except SurveyActive as error:
            self.resolver_error(409, "survey_active", str(error))
            return
        except Unavailable:
            self.resolver_error(410, "unavailable", "The Alamat request is unavailable or expired.")
            return
        except InvalidAlamatCode as error:
            self.resolver_error(400, error.code, str(error))
            return
        except EntranceEvidenceError as error:
            self.resolver_error(422, "invalid_entrance_evidence", str(error))
            return
        except PartitionError as error:
            self.resolver_error(422, "invalid_frontage_partition", str(error))
            return
        except SurveyError as error:
            self.resolver_error(error.status, error.code, str(error))
            return
        except ValueError:
            self.resolver_error(400, "invalid_request", "Check the address request fields.")
            return
        except sqlite3.Error as error:
            LOG.warning("Address registry unavailable: %s", type(error).__name__)
            self.resolver_error(503, "service_unavailable", "The address registry is temporarily unavailable.")
            return
        self.respond(200, result)

    def checkout_request(self, site_id, operation, *, preflight=False):
        origin = self.headers.get("Origin")
        site = checkout_site(site_id, origin)
        if site is None or (operation != "check" and (
                site.get("alamatCode") is not True or not isinstance(site.get("name"), str) or not site["name"].strip()
        )):
            self.resolver_error(403, "origin_not_allowed", "This origin is not registered for the site.")
            return
        self.checkout_origin = origin
        if preflight:
            if self.headers.get("Access-Control-Request-Method") != "POST":
                self.resolver_error(403, "origin_not_allowed", "Use POST for checkout validation.")
                return
            self.send_response(204)
            self.cors_headers()
            self.send_header("Access-Control-Allow-Methods", "POST")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Max-Age", "600")
            self.end_headers()
            return
        if operation == "alamat/redeem":
            scope = f"alamat:poll:{site_id}"
            limit = positive_limit(site.get("checkoutPollsPerMinute")) or 600
        else:
            scope = site_id if operation == "check" else f"alamat:{site_id}"
            limit = positive_limit(site.get("checksPerMinute")) or 120
        if not allow_checkout_request(scope, limit):
            self.resolver_error(429, "rate_limited", "Address checks are temporarily limited.")
            return
        if operation == "check":
            self.address_request(lambda payload: check_address(payload, registry_path(), google_budget(site_id, site)))
        elif operation == "alamat/start":
            self.address_request(lambda payload: start_request(
                registry_path(), payload, site=site_id, origin=origin, merchant_name=site["name"],
                reserve_google=google_budget(site_id, site),
            ))
        else:
            self.address_request(lambda payload: redeem_checkout(
                registry_path(), site_id, origin, self.claim_value(payload, "checkoutToken"),
            ))

    @staticmethod
    def claim_value(payload, field):
        if not isinstance(payload, dict) or set(payload) != {field}:
            raise ValueError("Invalid Alamat request.")
        return payload[field]

    def public_origin(self):
        return os.environ.get("ALAMAT_PUBLIC_ORIGIN", "").rstrip("/") or "http://" + self.headers["Host"]

    def resident_session(self):
        cookie = SimpleCookie()
        with suppress(CookieError):
            cookie.load(self.headers.get("Cookie", ""))
        return cookie[RESIDENT_COOKIE].value if RESIDENT_COOKIE in cookie else None

    def claim_request(self, operation):
        if self.headers.get("Origin") != self.public_origin():
            self.resolver_error(403, "origin_not_allowed", "Open the Alamat address page to continue.")
            return
        scope = "alamat:preview" if operation == "preview" else "alamat:hosted"
        if not allow_checkout_request(scope, 240):
            self.resolver_error(429, "rate_limited", "Please try again shortly.")
            return

        def action(payload):
            path = registry_path()
            beta = os.environ.get("ALAMAT_BETA_CLAIMS") == "1"
            if operation == "preview":
                return claim_preview(path, payload, allow_street_review=beta)
            if operation == "start":
                return start_request(path, payload, beta=beta, reserve_google=None if beta else google_budget())
            if operation == "confirm":
                response, session = confirm_invite(path, self.claim_value(payload, "invite"))
                secure = "; Secure" if self.public_origin().startswith("https://") else ""
                self.resident_cookie = (
                    f"{RESIDENT_COOKIE}={session}; Path=/v1/claim; HttpOnly; SameSite=Lax; Max-Age=2592000{secure}"
                )
                return response
            session = self.resident_session()
            if operation == "entrance-evidence":
                return submit_entrance_evidence(path, payload, session)
            if operation == "delivery-details":
                return {"deliveryDetails": update_delivery_details(path, payload, session)}
            if operation == "status" and payload == {}:
                return saved_address(path, session)
            view = self.claim_value(payload, "viewToken")
            if operation == "status":
                return request_status(path, view, session)
            return approve_checkout(path, view, session)

        self.address_request(action, max_body=EVIDENCE_MAX_BODY if operation == "entrance-evidence" else DEFAULT_MAX_BODY)

    def resolver_error(self, status, code, message):
        self.respond(status, {"error": {"code": code, "message": message}})

    def local_host(self):
        return self.headers.get("Host") in (f"localhost:{PORT}", f"127.0.0.1:{PORT}")

    def do_GET(self):
        if not self.local_host():
            self.resolver_error(404, "not_found", "Route not found.")
            return
        path, _, query = self.path.partition("?")
        if path == house_survey_http.API or path.startswith((house_survey_http.API + "/", "/survey-evidence/")):
            try:
                if path.startswith("/survey-evidence/"):
                    self.serve_asset(*house_survey_http.media(path))
                else:
                    self.respond(200, house_survey_http.get(path, query))
            except SurveyError as error:
                self.resolver_error(error.status, error.code, str(error))
            except ValueError:
                self.resolver_error(400, "invalid_request", "Invalid survey query parameters.")
            except (sqlite3.Error, OSError):
                self.resolver_error(503, "survey_unavailable", "The survey archive is temporarily unavailable.")
            return
        if match := SURVEY_SELECTION_MAP.fullmatch(path):
            from google_survey_jobs import survey_households
            from survey_selection_map import selection_map
            try:
                # Render the archived survey with its local raster or its saved outline.
                picture = selection_map(survey_households({"jobId": match[1]}, selection_polygon))
            except ValueError:
                self.resolver_error(404, "not_found", "The saved survey area was not found.")
                return
            self.serve_asset(picture, "image/png")
            return
        if any(route.fullmatch(path) for route in (SURVEY_PHOTO_PAGE, SURVEY_PHOTO_BATCH_PAGE, HOUSEHOLD_RECORD_PAGE)):
            self.resolver_error(410, "survey_replaced", "The old capture page has been retired. Open the house survey evidence.")
            return
        review = REVIEW_PAGE.fullmatch(path)
        if review:
            batch, resource, frame, detail = review.groups()
            try:
                data = review_data(registry_path(), batch, int(frame) if frame else None)
            except sqlite3.Error:
                self.resolver_error(503, "service_unavailable", "The review database is temporarily unavailable.")
                return
            if not data or (frame and not data["photos"]) or (detail and not data["photos"][0].get("hasDetail")):
                self.resolver_error(404, "not_found", "Review not found.")
                return
            if resource == "data":
                self.respond(200, data)
            elif frame:
                filename = f"{int(frame)}-detail.jpg" if detail else f"{int(frame)}.jpg"
                try:
                    body = (media_folder(batch) / filename).read_bytes()
                except OSError:
                    self.resolver_error(404, "not_found", "Preview unavailable.")
                    return
                self.serve_asset(body, "image/jpeg")
            else:
                self.serve_asset(Path(__file__).with_name("street_review.html").read_bytes(), "text/html")
            return
        media = ENTRANCE_MEDIA_ROUTE.fullmatch(path)
        if media:
            try:
                photo = claim_photo(registry_path(), media[1], self.resident_session())
            except sqlite3.Error:
                photo = None
            if photo is None:
                self.resolver_error(404, "not_found", "Entrance photo unavailable.")
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/webp")
            self.send_header("Content-Length", str(len(photo)))
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(photo)
            return
        asset = CLAIM_ASSETS.get(path)
        if not asset:
            self.resolver_error(404, "not_found", "Route not found.")
            return
        filename, content_type = asset
        body = (Path(__file__).parent / filename).read_bytes()
        self.serve_asset(body, content_type, cache="no-cache" if path == CHECKOUT_SCRIPT else "no-store")

    def serve_asset(self, body, content_type, *, cache="no-store", image_sources="'self'"):
        self.send_response(200)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8" if not content_type.startswith("image/")
                         else content_type)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        if content_type == "text/html":
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; connect-src 'self'; "
                             f"style-src 'self' 'unsafe-inline'; img-src {image_sources}; frame-ancestors 'none'; "
                             "base-uri 'none'; form-action 'self'")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.checkout_origin = None
        match = CHECKOUT_ROUTE.fullmatch(self.path)
        if self.local_host() and match:
            self.checkout_request(match[1], match[2], preflight=True)
        else:
            self.resolver_error(404, "not_found", "Route not found.")

    def do_POST(self):
        self.checkout_origin = None
        self.resident_cookie = None
        claim = CLAIM_ROUTE.fullmatch(self.path)
        if self.local_host() and claim:
            self.claim_request(claim[1])
            return
        match = CHECKOUT_ROUTE.fullmatch(self.path)
        if self.local_host() and match:
            self.checkout_request(match[1], match[2])
            return
        origin = self.headers.get("Origin")
        if not self.local_host() or (
            origin and not re.fullmatch(r"http://(?:localhost|127\.0\.0\.1):[0-9]{1,5}", origin)
        ):
            self.respond(403, {"error": "This service accepts local requests only."})
            return
        if self.path in (ROUTE, CHECK_ROUTE):
            if self.authorized():
                if self.path == CHECK_ROUTE:
                    self.address_request(lambda payload: check_address(payload, registry_path(), google_budget()))
                else:
                    self.address_request(lambda payload: resolve_address(payload, registry_path()))
            return
        if self.path == REVIEW_API:
            if origin != f"http://{self.headers['Host']}":
                self.resolver_error(403, "origin_not_allowed", "Open the local review page to submit feedback.")
                return
            self.address_request(lambda payload: save_feedback(registry_path(), payload))
            return
        if self.path == house_survey_http.API or self.path.startswith(house_survey_http.API + "/"):
            max_body = house_survey_http.MAX_RECHECK_BODY if self.path == house_survey_http.RECHECK else 100_000
            self.address_request(lambda payload: english_archive(house_survey_http.post(self.path, payload)), max_body=max_body)
            return
        if self.path in RETIRED_SURVEY_ROUTES:
            self.address_request(retired_survey, max_body=100_000)
            return
        if route := LOCAL_ADDRESS_ROUTES.get(self.path):
            action, limit = route
            self.address_request(action, max_body=limit)
            return
        self.resolver_error(404, "not_found", "Route not found.")


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    house_survey_http.survey_service().start()
    print(f"alamat address service http://127.0.0.1:{PORT}", flush=True)
    server.serve_forever()
