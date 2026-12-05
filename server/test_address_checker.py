import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from address_checker import check_address
from checkout_access import allow_checkout_request, google_budget

GOOD = "No. 28A, Jalan Murni 3, 43000 Kajang, Selangor"
MISSING = Path("/missing-alamat-test-registry.sqlite3")


class CheckerTest(unittest.TestCase):
    def test_countrywide_checks_work_without_a_pilot_registry(self):
        for address, extra, status, code in (
            (GOOD, {}, "ok", None),
            (GOOD + ", Malaysia", {}, "ok", None),
            ("28 Jalan Murni 3, 01000 Kangar", {}, "ok", None),
            ("Jalan Murni 3, Taman Seri Murni, Kajang, Malaysia", {}, "fix", "missing_house_number"),
            ("28A", {"countryCode": "MY", "city": "Kajang"}, "fix", "missing_street"),
            (GOOD, {"postcode": "4300"}, "fix", "invalid_postcode"),
            (GOOD, {"postcode": "50000"}, "fix", "conflicting_postcode"),
            (GOOD, {"city": "Ipoh"}, "confirm", "postcode_locality_mismatch"),
            ("28A Jalan Murni 3, 43000 Ipoh", {"state": "Selangor"}, "confirm", "postcode_locality_mismatch"),
            ("No. 28, Jalan Murni 3, 99999, Kajang, Malaysia", {}, "confirm", "postcode_not_listed"),
            ("Kajang", {}, "unverified", None),
        ):
            with self.subTest(address=address, extra=extra):
                result = check_address({"address": address, **extra}, MISSING, None)
                self.assertEqual(result["status"], status)
                self.assertEqual([item["code"] for item in result["issues"]], [code] if code else [])

    def test_country_is_restricted_before_optional_google_lookup(self):
        for payload in (
            {"address": GOOD, "countryCode": "sg"},
            {"address": "28A Jalan Murni 3", "postcode": "43000", "city": "Singapore"},
            {"address": "10 Orchard Road Singapore 238823", "countryCode": "MY"},
            {"address": "20 Lake Road, United Kingdom SW1A 1AA"},
            {"address": "Jalan Lama 11, Indonesia, 43000"},
            {"address": "10 Orchard Road, 新加坡 238823"},
        ):
            with self.subTest(payload=payload):
                def unexpected_google():
                    self.fail("Foreign input must not request a Google call")
                response = check_address({**payload, "mode": "submit"}, MISSING, unexpected_google)
                self.assertEqual(response["status"], "fix")
                self.assertEqual(response["issues"][0]["code"], "unsupported_country")
        self.assertEqual(check_address({"address": "28 Jalan Thailand, 43000 Kajang"}, MISSING, None)["status"], "ok")
        result = check_address({"address": "5 Main Street, New York, 10000", "countryCode": "MY"}, MISSING, None)
        self.assertIn("country_unverified", [item["code"] for item in result["issues"]])

    @patch.dict(os.environ, {"GOOGLE_ADDRESS_VALIDATION_API_KEY": "test-key"})
    @patch("address_checker.httpx.Client", autospec=True)
    def test_google_can_suggest_but_never_resolves_a_gate(self, client):
        post = client.return_value.__enter__.return_value.post
        post.return_value.json.return_value = {"result": {
            "verdict": {"validationGranularity": "PREMISE", "hasReplacedComponents": True},
            "address": {
                "postalAddress": {"regionCode": "MY"},
                "formattedAddress": "28B, Jalan Murni 3, 43000 Kajang",
                "addressComponents": [
                    {"componentType": "street_number", "replaced": True},
                    {"componentType": "country", "componentName": {"text": "Malaysia"}, "confirmationLevel": "CONFIRMED"},
                ],
            },
            "geocode": {"location": {"latitude": 1, "longitude": 2}},
        }}
        self.assertEqual(check_address({"address": GOOD}, MISSING, lambda: True)["source"], "local")
        post.assert_not_called()
        response = check_address({"address": GOOD, "mode": "submit"}, MISSING, lambda: True)
        self.assertEqual(response["status"], "confirm")
        self.assertEqual(response["issues"][0]["field"], "houseNumber")
        self.assertEqual(response["suggestedAddress"], "28B, Jalan Murni 3, 43000 Kajang")
        self.assertEqual(post.call_args.kwargs["json"]["address"], {"regionCode": "MY", "addressLines": [GOOD]})
        self.assertEqual(set(response), {"status", "source", "issues", "suggestedAddress"})
        post.return_value.json.return_value["result"]["address"]["postalAddress"]["regionCode"] = "SG"
        response = check_address({"address": GOOD, "mode": "submit"}, MISSING, lambda: True)
        self.assertEqual(response["issues"][0]["code"], "unsupported_country")
        self.assertNotIn("suggestedAddress", response)
        post.side_effect = httpx.ReadTimeout("timed out")
        response = check_address({"address": GOOD, "mode": "submit"}, MISSING, lambda: True)
        self.assertEqual(response["source"], "local")
        self.assertEqual(response["status"], "unverified")
        self.assertEqual(response["issues"][0]["code"], "google_unavailable")

    def test_submit_returns_a_postcode_conflict_before_google_can_replace_it(self):
        payload = {"address": GOOD, "city": "Ipoh", "mode": "submit"}
        reserve = Mock(return_value=True)
        with patch.dict(os.environ, {"GOOGLE_ADDRESS_VALIDATION_API_KEY": "test-key"}), patch(
            "address_checker.google_check", return_value={"status": "confirm", "source": "google", "issues": []},
        ) as google:
            response = check_address(payload, MISSING, reserve)
        reserve.assert_not_called()
        google.assert_not_called()
        self.assertEqual(response["status"], "confirm")
        self.assertEqual(response["source"], "local")
        self.assertEqual(response["issues"][0]["code"], "postcode_locality_mismatch")

    def test_google_pause_keeps_checkout_validation_local(self):
        reserve = Mock(return_value=True)
        with patch.dict(os.environ, {"VITE_ALAMAT_GOOGLE_PAUSED": "1", "GOOGLE_ADDRESS_VALIDATION_API_KEY": "test-key"}), \
                patch("address_checker.google_check") as google:
            response = check_address({"address": GOOD, "mode": "submit"}, MISSING, reserve)
        reserve.assert_not_called()
        google.assert_not_called()
        self.assertEqual(response["source"], "local")

    @patch.dict(os.environ, {"GOOGLE_ADDRESS_VALIDATION_API_KEY": "test-key"})
    @patch("address_checker.httpx.Client", autospec=True)
    def test_google_only_clears_country_block_when_it_confirms_a_malaysian_address(self, client):
        post = client.return_value.__enter__.return_value.post
        postal = {"postalAddress": {"regionCode": "MY"}}
        verdict = {"validationGranularity": "ROUTE"}
        post.return_value.json.return_value = {"result": {"verdict": verdict, "address": postal}}
        payload = {"address": "20 Riverside Avenue", "mode": "submit"}
        for flags in ({}, {"hasInferredComponents": True}):
            with self.subTest(flags=flags):
                verdict.update(flags)
                response = check_address(payload, MISSING, lambda: True)
                self.assertIn("country_unverified", [issue["code"] for issue in response["issues"]])
        verdict.update(hasInferredComponents=False, validationGranularity="PREMISE", addressComplete=True)
        country = {"componentType": "country", "componentName": {"text": "Malaysia"},
                   "confirmationLevel": "CONFIRMED", "inferred": True}
        postal["addressComponents"] = [
            {"componentType": "street_number", "confirmationLevel": "CONFIRMED"}, country,
        ]
        response = check_address(payload, MISSING, lambda: True)
        self.assertIn("country_unverified", [issue["code"] for issue in response["issues"]])
        country.update(inferred=False, confirmationLevel="UNCONFIRMED_BUT_PLAUSIBLE")
        response = check_address(payload, MISSING, lambda: True)
        self.assertIn("country_unverified", [issue["code"] for issue in response["issues"]])
        country["confirmationLevel"] = "CONFIRMED"
        self.assertEqual(check_address(payload, MISSING, lambda: True), {"status": "ok", "source": "google", "issues": []})

    @patch.dict(os.environ, {"GOOGLE_ADDRESS_VALIDATION_API_KEY": "test-key"})
    @patch("address_checker.httpx.Client", autospec=True)
    def test_unconfirmed_google_country_overrides_local_malaysian_context(self, client):
        post = client.return_value.__enter__.return_value.post
        country = {"componentType": "country", "confirmationLevel": "UNCONFIRMED_AND_SUSPICIOUS"}
        postal = {
            "postalAddress": {"regionCode": "MY"},
            "formattedAddress": GOOD + ", Malaysia",
            "missingComponentTypes": ["street_number"],
            "addressComponents": [country],
        }
        post.return_value.json.return_value = {"result": {"verdict": {}, "address": postal}}
        self.assertEqual(check_address({"address": GOOD}, MISSING, None)["status"], "ok")
        payload = {"address": GOOD, "mode": "submit"}
        confirmed = {**country, "componentName": {"text": "Malaysia"}, "confirmationLevel": "CONFIRMED"}
        for components in ([country], [{**confirmed, "inferred": True}], [{**confirmed, "componentName": None}], []):
            with self.subTest(components=components):
                postal["addressComponents"] = components
                result = check_address(payload, MISSING, lambda: True)
                self.assertEqual(result["source"], "google")
                self.assertEqual([item["code"] for item in result["issues"]], ["country_unverified"])
                self.assertNotIn("suggestedAddress", result)
        postal["addressComponents"] = [{**confirmed, "componentName": {"text": "Singapore"}}]
        result = check_address(payload, MISSING, lambda: True)
        self.assertEqual([item["code"] for item in result["issues"]], ["unsupported_country"])

    def test_malaysia_label_without_locality_or_postcode_does_not_confirm_country(self):
        for address in ("Malaysia", "170 Jalan Besar, 208851, Malaysia", "350 5th Avenue, New York, NY 10118, Malaysia"):
            with self.subTest(address=address):
                result = check_address({"address": address, "countryCode": "MY"}, MISSING, None)
                self.assertIn("country_unverified", [item["code"] for item in result["issues"]])

    def test_checkout_rate_limit_resets_on_next_minute(self):
        with patch("checkout_access.WINDOWS", {}), patch("checkout_access.time", return_value=120) as clock:
            self.assertTrue(allow_checkout_request("site", limit=1))
            self.assertFalse(allow_checkout_request("site", limit=1))
            clock.return_value = 180
            self.assertTrue(allow_checkout_request("site", limit=1))

    def test_provider_budgets_are_shared_and_persisted(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
            "ALAMAT_GOOGLE_DAILY_LIMIT": "2",
            "ALAMAT_GOOGLE_QUOTA_DB": str(Path(directory) / "usage.sqlite"),
        }):
            site = {"googleDailyLimit": 1}
            self.assertTrue(google_budget("alpha", site)())
            self.assertFalse(google_budget("alpha", site)())
            self.assertTrue(google_budget("beta", site)())
            self.assertFalse(google_budget()())
