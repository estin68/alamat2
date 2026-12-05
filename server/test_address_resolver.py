import json
import sys
import tempfile
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import addresses
from address_mcp import CONTRACT, TOOL_NAME
from address_resolver import ROUTE, resolve_address
from address_photo_evidence import photo_key, upload_scope
from alamat_codes import registry, verified_entrance
from import_addresses import import_registry
from map_address_search import official_references

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "test" / "fixtures" / "address-pilot.json"
TOKEN = "test-only-key"

CASES = [
    ("28 Jalan Murni 3, Taman Seri Murni", "resolved", "demo_28"),
    ("Jln Murni 3, No. 28, Seri Murni", "resolved", "demo_28"),
    ("43000 Malaysia, Tmn Seri Murni, Jalan Seri Murni 3, 28", "resolved", "demo_28"),
    ("28 Jalan Murin 3, Seri Murni", "resolved", "demo_28"),
    ("26 Jalan Murni 3", "needs_clarification", "missing_pilot_area"),
    ("26 Jalan Murni 3, Malaysia", "needs_clarification", "missing_pilot_area"),
    ("26 Jalan Seri Murni 3", "needs_clarification", "missing_pilot_area"),
    ("26 Jalan Murni 3, 43000", "resolved", "demo_26"),
    ("28a Jalan Murni 3, 43000", "resolved", "demo_28a"),
    ("28A Jalan Murni 3, Taman Seri Murni, 43000 Kajang, Selangor", "resolved", "demo_28a"),
    ("28A Jalan Murni 3, Taman Seri Murni, Kajang, Selangor", "resolved", "demo_28a"),
    ("28A Jalan Murni 3, Kajang, 43000, Selangor", "resolved", "demo_28a"),
    ("28A Jalan Murni 3, Kajang, Selangor", "needs_clarification", "missing_pilot_area"),
    ("28A Jalan Murni 3, Taman Seri Murni, 43000 Kajang, Perak", "needs_clarification", "postcode_locality_mismatch"),
    ("28A Jalan Murni 3, Ipoh, 43000, Selangor", "needs_clarification", "postcode_locality_mismatch"),
    ("28A Jalan Murni 3, Taman Seri Murni, Ipoh, Perak", "needs_clarification", "postcode_locality_mismatch"),
    ("28A Jalan Murni 3, 43000, Kajang, Selangor, Unit B-12-3", "needs_clarification", "unrecognized_address_parts"),
    ("28 Jalan Murni 4, 43000", "needs_verification", "entrance_or_approach_unverified"),
    ("28 Seri Murni", "needs_clarification", "missing_street"),
    ("Jalan Murni 3, 43000", "needs_clarification", "missing_house_number"),
    ("28 Jalan Murin 3", "needs_clarification", "missing_pilot_area"),
    ("28 Jalan Murni 30, Seri Murni", "needs_clarification", "unknown_street"),
    ("28 Jalan Murni 3, Seri Murni, 50000", "needs_clarification", "conflicting_postcode"),
    ("28 Jalan Murni 3, 50000", "not_found", "out_of_coverage"),
    ("28 Jalan Murni 3, Taman Seri Murni, Singapore", "not_found", "unsupported_country"),
    ("42 Jalan Murni 3, Seri Murni", "not_found", "no_match"),
]


class RegistryTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "addresses.sqlite3"
        self.snapshot = json.loads(FIXTURE.read_text(encoding="utf-8"))
        import_registry(self.snapshot, self.database)

    def resolve(self, address):
        return resolve_address({"address": address}, self.database)

    def test_matches_only_the_exact_house_on_the_identified_street(self):
        for address, status, detail in CASES:
            with self.subTest(address=address):
                result = self.resolve(address)
                self.assertEqual(result["status"], status)
                self.assertEqual(result.get("addressId", result.get("reason")), detail)
                if status != "resolved":
                    self.assertNotIn("entrance", result)
        result = self.resolve(CASES[0][0])
        self.assertEqual(result["address"]["street"], "Jalan Murni 3")
        self.assertEqual(result["approachStreet"], "Jalan Belakang")
        self.assertEqual(result["entrance"], {"lat": 0.01005, "lng": 0.01})

    def test_photo_confirmation_cannot_route_or_attach_media_to_an_obstructed_estimate(self):
        text = CASES[0][0]
        original = self.resolve(text)
        street, number = original["address"]["street"], original["address"]["houseNumber"]
        address_id = original["addressId"]
        scope = original["address"]
        identity = photo_key(scope["postcode"], scope["locality"], street, number)
        with registry(self.database, write=True) as db:
            data = json.loads(db.execute("SELECT verification FROM addresses WHERE id=?", (address_id,)).fetchone()[0])
            data["surveyProof"] = {"method": "operator_photo_feedback", "locationMethod": "plate_ray_to_satellite_cell"}
            db.execute("UPDATE addresses SET verification=? WHERE id=?", (json.dumps(data), address_id))
        with (patch("google_survey_jobs.current_photo_review_location", create=True) as locate,
              patch("map_address_search.registry_path", return_value=self.database),
              registry(self.database) as db):
            for supported in (None, {"candidateId": "home"}):
                with self.subTest(supported=supported):
                    locate.return_value = supported
                    resolved = self.resolve(text)
                    pins, _ = official_references(scope, street)
                    entrance = verified_entrance(db, address_id)
                    (_, upload_point), _ = upload_scope(db, scope, identity)
                    expected_point = original["entrance"] if supported else None
                    self.assertEqual(resolved.get("entrance"), expected_point)
                    self.assertEqual(number in pins, bool(supported))
                    self.assertEqual(entrance and entrance["entrance"], expected_point)
                    self.assertEqual(upload_point, expected_point)
                    if not supported:
                        self.assertEqual(resolved["reason"], "entrance_location_pending")
            self.assertTrue(all(call.args[0].resolve() == self.database.resolve() for call in locate.call_args_list))

    def test_registered_street_with_same_alias_requires_clarification(self):
        self.snapshot["streets"][1]["aliases"] = ["Jalan Seri Murni 3"]
        import_registry(self.snapshot, self.database)
        self.assertEqual(self.resolve("28 Jalan Seri Murni 3")["reason"], "ambiguous_street")

    def test_locality_alone_cannot_be_treated_as_a_street_alias(self):
        self.snapshot["streets"][0]["aliases"].append("Seri Murni")
        import_registry(self.snapshot, self.database)
        self.assertEqual(self.resolve("28 Taman Seri Murni")["reason"], "missing_street")

    def test_federal_territory_names_agree_with_the_postcode(self):
        self.snapshot["coverage"]["postcode"] = "53300"
        self.database = self.database.with_name("kuala-lumpur-pilot.sqlite3")
        import_registry(self.snapshot, self.database)
        for state in ("W.P. Kuala Lumpur", "WP Kuala Lumpur", "Wilayah Persekutuan Kuala Lumpur"):
            with self.subTest(state=state):
                result = self.resolve(f"28A Jalan Murni 3, 53300 Kuala Lumpur, {state}")
                self.assertEqual(result["addressId"], "demo_28a")
        conflict = self.resolve("28A Jalan Murni 3, 53300 Kuala Lumpur, Wilayah Persekutuan Labuan")
        self.assertEqual(conflict["reason"], "postcode_locality_mismatch")
        self.assertNotIn("entrance", conflict)
        split_city = self.resolve("28A Jalan Murni 3, Kuala 53300 Lumpur")
        self.assertEqual(split_city["reason"], "unrecognized_address_parts")
        self.assertNotIn("entrance", split_city)

    def test_conflict_does_not_return_even_the_only_verified_gate(self):
        self.snapshot["addresses"].append({
            "addressId": "conflict", "street": "Jalan Murni 3", "houseNumber": "28",
        })
        import_registry(self.snapshot, self.database)
        result = self.resolve(CASES[0][0])
        self.assertEqual(result["reason"], "conflicting_records")
        self.assertNotIn("entrance", result)

    def test_bad_import_preserves_the_previous_registry(self):
        self.snapshot["addresses"][1]["verification"]["entrance"]["lng"] = 999
        with self.assertRaises(ValueError):
            import_registry(self.snapshot, self.database)
        self.assertEqual(self.resolve(CASES[0][0])["addressId"], "demo_28")
        self.snapshot["addresses"] = {}
        with self.assertRaises(ValueError):
            import_registry(self.snapshot, self.database)
        self.assertEqual(self.resolve(CASES[0][0])["addressId"], "demo_28")

    def test_reimport_can_correct_a_gate_while_preserving_the_id(self):
        self.snapshot["addresses"][1]["verification"]["entrance"]["lat"] = 0.02
        import_registry(self.snapshot, self.database)
        result = self.resolve(CASES[0][0])
        self.assertEqual(result["addressId"], "demo_28")
        self.assertEqual(result["entrance"]["lat"], 0.02)

    def test_explicit_foreign_country_cannot_resolve_or_be_imported(self):
        result = resolve_address({"address": CASES[0][0], "countryCode": "SG"}, self.database)
        self.assertEqual(result, {"status": "not_found", "reason": "unsupported_country"})
        self.snapshot["coverage"]["countryCode"] = "SG"
        with self.assertRaisesRegex(ValueError, "Malaysia"):
            import_registry(self.snapshot, self.database)
        self.assertEqual(self.resolve(CASES[0][0])["addressId"], "demo_28")

    def test_checker_applies_pilot_city_rules_only_to_a_matching_street_or_area(self):
        from address_checker import check_address

        for payload in ({"address": "24 Jalan Besar", "city": "Ipoh", "state": "Perak"},
                        {"address": "24 Jalan Besar, Ipoh, Perak, Malaysia"}):
            self.assertEqual(check_address(payload, self.database, None), {"status": "ok", "source": "local", "issues": []})
        registered = {"address": "28 Jalan Murni 3", "city": "Ipoh", "state": "Perak"}
        self.assertEqual(check_address(registered, self.database, None)["issues"][0]["code"], "pilot_city_mismatch")


class IntegrationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        database = Path(directory.name) / "addresses.sqlite3"
        import_registry(json.loads(FIXTURE.read_text(encoding="utf-8")), database)
        options = patch.dict("os.environ", {
            "ALAMAT_ADDRESS_DB": str(database),
            "ALAMAT_RESOLVER_TOKENS": f"obsolete-test-key,{TOKEN}",
            "ALAMAT_CHECKOUT_SITES": json.dumps({"test-site": {"origins": ["https://shop.example"]}}),
            "GOOGLE_ADDRESS_VALIDATION_API_KEY": "",
        })
        options.start()
        self.addCleanup(options.stop)
        server = ThreadingHTTPServer(("127.0.0.1", 0), addresses.Handler)
        port = patch.object(addresses, "PORT", server.server_port)
        port.start()
        self.addCleanup(port.stop)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.endpoint = f"http://127.0.0.1:{server.server_port}{ROUTE}"

    def request(self, payload, token=TOKEN, *, route=ROUTE, origin=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if origin:
            headers["Origin"] = origin
        request = Request(self.endpoint.removesuffix(ROUTE) + route, data=payload, headers=headers)
        with urlopen(request, timeout=5) as response:
            return json.load(response)

    def test_beta_admission_is_first_party_and_rechecked_at_start(self):
        from address_resolver import registry_path
        from alamat_codes import pending_requests
        origin = self.endpoint.removesuffix(ROUTE)
        preview = "/v1/claim/preview"
        start = "/v1/claim/start"
        outside = json.dumps({"address": "7 Jalan Merdeka, 30000 Ipoh, Perak"}).encode()
        covered = json.dumps({"address": "28 Jalan Murni 3, Taman Seri Murni, 43000 Kajang, Selangor"}).encode()
        with patch.dict("os.environ", {"ALAMAT_BETA_CLAIMS": "1", "ALAMAT_PUBLIC_ORIGIN": origin}):
            self.assertEqual(self.request(outside, token=None, route=preview, origin=origin)["status"], "out_of_coverage")
            self.assertEqual(self.request(covered, token=None, route=preview, origin=origin)["status"], "eligible")
            self.assertEqual(pending_requests(registry_path()), [])
            with self.assertRaises(HTTPError) as rejected_origin:
                self.request(covered, token=None, route=preview, origin="https://shop.example")
            with rejected_origin.exception as response:
                self.assertEqual(response.code, 403)
            with self.assertRaises(HTTPError) as rejected_start:
                self.request(outside, token=None, route=start, origin=origin)
            with rejected_start.exception as response:
                self.assertEqual(response.code, 422)
                self.assertEqual(json.load(response)["error"]["code"], "out_of_coverage")
            self.assertEqual(pending_requests(registry_path()), [])
            result = self.request(covered, token=None, route=start, origin=origin)
            self.assertEqual(pending_requests(registry_path())[0]["request_id"], result["requestId"])

    def test_surveyed_street_evidence_http_contract(self):
        import base64
        from io import BytesIO

        from jsonschema import Draft202012Validator
        from PIL import Image

        origin = self.endpoint.removesuffix(ROUTE)
        address = {"address": "14 Jalan Desa Temiang 1, Taman Desa Temiang, 70200 Seremban"}
        spec = json.loads(CONTRACT.read_text())

        def call(operation, body, allowed_origin=origin):
            return self.request(json.dumps(body).encode(), token=None, route="/v1/claim/" + operation,
                                origin=allowed_origin)

        def validate(name, data):
            Draft202012Validator({"$ref": f"#/components/schemas/{name}", "components": spec["components"]}).validate(data)

        with patch.dict("os.environ", {"ALAMAT_BETA_CLAIMS": "1", "ALAMAT_PUBLIC_ORIGIN": origin}):
            preview = call("preview", address)
            self.assertEqual(preview["status"], "entrance_details_needed")
            validate("ClaimPreview", preview)
            view = {"viewToken": call("start", address)["viewToken"]}
            details = call("status", view)
            self.assertEqual(details["status"], "entrance_details_needed")
            validate("ClaimStatus", details)

            with self.assertRaises(HTTPError) as denied:
                call("entrance-evidence", {**view, "pin": {"lat": 2.7598, "lng": 101.9353}}, "https://shop.example")
            with denied.exception as response:
                self.assertEqual(response.code, 403)

            source = BytesIO()
            Image.effect_noise((130, 130), 70).convert("RGB").save(source, "JPEG", quality=90)
            photo = base64.b64encode(source.getvalue()).decode()
            self.assertGreater(len(photo), 4096)
            saved = call("entrance-evidence", {**view, "photo": photo})
            self.assertEqual(saved["status"], "pending_review")
            self.assertEqual(saved["entranceEvidence"], "photo")
            self.assertNotIn("photo", saved)
            self.assertNotIn("alamatCode", saved)
            validate("ClaimStatus", saved)
            self.assertEqual(call("status", view), saved)

    def test_entrance_photo_requires_the_bound_resident_cookie(self):
        from PIL import Image
        from address_resolver import registry_path
        from alamat_codes import confirm_invite, invite_resident, start_request

        path = registry_path()
        snapshot = json.loads(FIXTURE.read_text())
        snapshot["addresses"][1]["verification"]["entranceMedia"] = {
            "assetKey": "request-test-photo", "kind": "photo", "visibility": "resident",
        }
        import_registry(snapshot, path)
        photo_file = path.parent / "request-test-photo.webp"
        Image.new("RGB", (1, 1)).save(photo_file)
        claim = start_request(path, {"address": CASES[0][0]})
        _, owner = confirm_invite(path, invite_resident(path, claim["requestId"], "photo-resident", "demo_28"))
        url = self.endpoint.removesuffix(ROUTE) + "/v1/claim/entrance-media/request-test-photo"
        with patch.dict("os.environ", {"ALAMAT_ENTRANCE_MEDIA_DIR": str(path.parent)}):
            with self.assertRaises(HTTPError) as denied:
                urlopen(url, timeout=5)
            with denied.exception as response:
                self.assertEqual(response.code, 404)
            request = Request(url, headers={"Cookie": f"alamat_resident={owner}"})
            with urlopen(request, timeout=5) as response:
                self.assertEqual(response.headers.get_content_type(), "image/webp")
                self.assertEqual(response.headers["Cache-Control"], "private, no-store")
                self.assertEqual(response.read(), photo_file.read_bytes())

    async def test_http_and_mcp_return_the_same_results(self):
        from alamat_codes import confirm_invite, invite_resident, start_request
        from address_resolver import registry_path

        path = registry_path()
        request = start_request(path, {"address": "28 Jalan Murni 3, Taman Seri Murni"})
        claim, _ = confirm_invite(path, invite_resident(path, request["requestId"], "resident-test", "demo_28"))
        schemas = json.loads(CONTRACT.read_text(encoding="utf-8"))["components"]["schemas"]
        config = StdioServerParameters(
            command=sys.executable,
            args=["-B", str(ROOT / "server" / "address_mcp.py")],
            env={"ALAMAT_RESOLVER_URL": self.endpoint, "ALAMAT_RESOLVER_TOKEN": TOKEN},
        )
        async with stdio_client(config) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            tool = next(tool for tool in (await session.list_tools()).tools if tool.name == TOOL_NAME)
            self.assertEqual(tool.name, TOOL_NAME)
            self.assertEqual(tool.outputSchema, schemas["ResolveResult"])
            for address, status, detail in CASES:
                with self.subTest(address=address):
                    payload = {"address": address}
                    http = self.request(json.dumps(payload).encode())
                    mcp = await session.call_tool(TOOL_NAME, payload)
                    self.assertFalse(mcp.isError, mcp.content)
                    self.assertEqual(http["status"], status)
                    self.assertEqual(http, mcp.structuredContent)
                    self.assertEqual(http.get("addressId", http.get("reason")), detail)
                    if status == "needs_clarification":
                        self.assertNotIn("entrance", http)
                    if detail == "missing_pilot_area":
                        self.assertEqual(http["question"], "What is the Taman or postcode?")
                    if http.get("addressId") == "demo_28":
                        self.assertEqual(http["alamatCode"], claim["alamatCode"])
            for payload in (
                {"address": "28 Jalan Murni 3, 43000 Kajang"},
                {"address": "28A Jalan Murni 3, 43000 Kajang", "mode": "submit"},
                {"address": "Jalan Murni 3, Taman Seri Murni"},
                {"address": "28A Jalan Murni 3", "postcode": "43000", "city": "Ipoh"},
                {"address": "Somewhere outside the pilot"},
                {"address": "10 Orchard Road, Singapore 238823", "countryCode": "MY"},
            ):
                data = json.dumps(payload).encode()
                http = self.request(data, route="/v1/addresses/check")
                browser = self.request(data, token=None, route="/v1/checkout/test-site/check", origin="https://shop.example")
                mcp = await session.call_tool("check_address", payload)
                self.assertFalse(mcp.isError, mcp.content)
                self.assertEqual(http, mcp.structuredContent)
                self.assertEqual(http, browser)
                self.assertNotIn("entrance", browser)

    def test_checkout_preflight_and_post_require_a_registered_origin(self):
        url = self.endpoint.removesuffix(ROUTE) + "/v1/checkout/test-site/check"
        preflight = Request(url, method="OPTIONS", headers={
            "Origin": "https://shop.example", "Access-Control-Request-Method": "POST",
        })
        with urlopen(preflight, timeout=5) as response:
            self.assertEqual(response.status, 204)
            self.assertEqual(response.headers["Access-Control-Allow-Origin"], "https://shop.example")
        with self.assertRaises(HTTPError) as denied:
            self.request(b'{"address":"28A"}', token=None, route="/v1/checkout/test-site/check",
                         origin="https://other.example")
        self.assertEqual(denied.exception.code, 403)
        self.assertNotIn("Access-Control-Allow-Origin", denied.exception.headers)
        denied.exception.close()

    def test_checkout_script_revision_uses_current_script_and_revalidates(self):
        origin = self.endpoint.removesuffix(ROUTE)
        script = (ROOT / "server" / "checkout.v1.js").read_bytes()
        for path in ("/v1/checkout.v1.js", "/v1/checkout.v1.js?rev=3"):
            with urlopen(origin + path, timeout=5) as response:
                self.assertEqual(response.headers["Cache-Control"], "no-cache")
                self.assertEqual(response.read(), script)
        for path, asset in (("/?utm_source=mail", "alamat-home.html"), ("/merchants?ref=home", "alamat-merchants.html")):
            with urlopen(origin + path, timeout=5) as response:
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertEqual(response.read(), (ROOT / "server" / asset).read_bytes())

    def test_checkout_reports_invalid_code_checksum(self):
        merchant = "https://shop.example"
        sites = {"test-site": {"origins": [merchant], "name": "Test shop", "alamatCode": True}}
        with patch.dict("os.environ", {"ALAMAT_CHECKOUT_SITES": json.dumps(sites)}):
            with self.assertRaises(HTTPError) as bad:
                self.request(b'{"code":"ALM-1234-5678-N"}', token=None,
                             route="/v1/checkout/test-site/alamat/start", origin=merchant)
        with bad.exception as response:
            self.assertEqual(response.code, 400)
            self.assertEqual(json.load(response)["error"]["code"], "invalid_code_checksum")

    def test_checkout_poll_budget_is_separate_from_start_and_reports_retry_after(self):
        origin = "https://shop.example"
        sites = {"test-site": {
            "origins": [origin], "name": "Test shop", "alamatCode": True,
            "checksPerMinute": 2, "checkoutPollsPerMinute": 1,
        }}
        routes = {"start": "/v1/checkout/test-site/alamat/start", "poll": "/v1/checkout/test-site/alamat/redeem"}
        with patch.dict("os.environ", {"ALAMAT_CHECKOUT_SITES": json.dumps(sites)}), \
                patch("checkout_access.WINDOWS", {}), patch("checkout_access.time", return_value=130):
            checkout = self.request(b'{}', token=None, route=routes["start"], origin=origin)
            body = json.dumps({"checkoutToken": checkout["checkoutToken"]}).encode()
            self.assertEqual(self.request(body, token=None, route=routes["poll"], origin=origin), {"status": "pending"})
            with self.assertRaises(HTTPError) as limited:
                self.request(body, token=None, route=routes["poll"], origin=origin)
            self.assertEqual(limited.exception.code, 429)
            self.assertEqual(limited.exception.headers["Retry-After"], "50")
            self.assertEqual(limited.exception.headers["Access-Control-Expose-Headers"], "Retry-After")
            limited.exception.close()
            another = self.request(b'{}', token=None, route=routes["start"], origin=origin)
            self.assertNotEqual(checkout["checkoutToken"], another["checkoutToken"])

    def test_checkout_and_claim_reject_unconfirmed_google_country_before_creating_request(self):
        from alamat_codes import pending_requests
        from address_resolver import registry_path

        merchant = "https://shop.example"
        hosted = self.endpoint.removesuffix(ROUTE)
        sites = {"test-site": {
            "origins": [merchant], "name": "Test shop", "alamatCode": True, "googleDailyLimit": 4,
        }}
        routes = (("/v1/checkout/test-site/alamat/start", merchant), ("/v1/claim/start", hosted))
        good = b'{"address":"28 Jalan Murni 3, Taman Seri Murni"}'
        mislabeled = b'{"address":"170 Jalan Besar, 208851, Malaysia","countryCode":"MY"}'
        with patch.dict("os.environ", {
            "ALAMAT_CHECKOUT_SITES": json.dumps(sites),
            "GOOGLE_ADDRESS_VALIDATION_API_KEY": "test-key",
            "ALAMAT_GOOGLE_DAILY_LIMIT": "8",
            "ALAMAT_GOOGLE_QUOTA_DB": str(registry_path().with_name("test-quota.sqlite3")),
        }), patch("address_checker.httpx.Client", autospec=True) as client, patch("checkout_access.WINDOWS", {}):
            post = client.return_value.__enter__.return_value.post
            post.return_value.json.return_value = {"result": {
                "verdict": {"possibleNextAction": "FIX", "hasUnconfirmedComponents": True},
                "address": {
                    "postalAddress": {"regionCode": "MY"},
                    "addressComponents": [{"componentType": "country", "confirmationLevel": "UNCONFIRMED_AND_SUSPICIOUS"}],
                },
            }}
            for route, origin in routes:
                for payload, provider_calls in ((good, 1), (mislabeled, 0)):
                    before = post.call_count
                    with self.subTest(route=route, payload=payload), self.assertRaises(HTTPError) as denied:
                        self.request(payload, token=None, route=route, origin=origin)
                    self.assertEqual(denied.exception.code, 422)
                    with denied.exception as response:
                        self.assertEqual(json.load(response)["error"]["code"], "country_unverified")
                    self.assertEqual(post.call_count - before, provider_calls)
            self.assertEqual(pending_requests(registry_path()), [])

    def test_http_distinguishes_request_auth_and_registry_errors(self):
        payload = b'{"address": "28 Jalan Murni 3"}'
        with self.assertRaises(HTTPError) as unauthorized:
            self.request(payload, token="unknown")
        self.assertEqual(unauthorized.exception.code, 401)
        unauthorized.exception.close()
        with self.assertRaises(HTTPError) as invalid:
            self.request(b'{"address": ""}')
        self.assertEqual(invalid.exception.code, 400)
        invalid.exception.close()
        for route in (ROUTE, "/api/addresses/candidates"):
            with self.subTest(route=route), self.assertRaises(HTTPError) as malformed:
                self.request(b'{"address":', route=route)
            with malformed.exception as error:
                self.assertEqual(error.code, 400)
        saved = self.request(b'{"addressId":"demo_28"}', token=None, route="/api/addresses/saved-entrance")
        self.assertEqual(saved["status"], "saved")
        with self.assertRaises(HTTPError) as oversized:
            self.request(b" " * 4097, token=None, route="/api/addresses/saved")
        with oversized.exception as error:
            self.assertEqual(error.code, 413)
        with patch.dict("os.environ", {"ALAMAT_ADDRESS_DB": str(ROOT / "test" / "missing.sqlite3")}):
            with self.assertRaises(HTTPError) as unavailable:
                self.request(payload)
        self.assertEqual(unavailable.exception.code, 503)
        unavailable.exception.close()


if __name__ == "__main__":
    unittest.main()
