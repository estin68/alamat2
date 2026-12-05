"""Offline address intake and entrance resolution regression cases."""

import json
import tempfile
import unittest
from pathlib import Path

from address_checker import check_address
from address_country import COUNTRY_BLOCKS, CountryScopeError
from address_resolver import resolve_address
from alamat_codes import pending_requests, start_request
from import_addresses import import_registry

FIXTURES = Path(__file__).resolve().parent.parent / "test" / "fixtures"


class AddressRegressionTest(unittest.TestCase):
    def test_public_samples(self):
        snapshot = json.loads((FIXTURES / "address-pilot.json").read_text(encoding="utf-8"))
        snapshot["coverage"] = {"locality": "Pekan Sungai Siput", "postcode": "31100"}
        snapshot["streets"] = [{"name": "Jalan Besar"}]
        # Use a synthetic gate with the public address text to test a potential wrong match.
        snapshot["addresses"] = [{
            **snapshot["addresses"][0], "addressId": "fixture_sungai_siput_1",
            "houseNumber": "1", "street": "Jalan Besar",
        }]
        self.check_samples("public", snapshot)

    def test_synthetic_samples(self):
        snapshot = json.loads((FIXTURES / "address-pilot.json").read_text(encoding="utf-8"))
        self.check_samples("synthetic", snapshot)

    def check_samples(self, group, snapshot):
        cases = json.loads((FIXTURES / "address-regression.json").read_text(encoding="utf-8"))[group]
        merchant = {"site": "test-shop", "origin": "https://shop.example", "merchant_name": "Test Shop"}
        with tempfile.TemporaryDirectory() as directory:
            registry = Path(directory) / "addresses.sqlite3"
            import_registry(snapshot, registry)
            for case in cases:
                payload = case["input"]
                with self.subTest(case=case["id"], operation="check"):
                    checked = check_address(payload, registry, None)
                    self.assertEqual([checked["status"], *(issue["code"] for issue in checked["issues"])], case["check"])
                with self.subTest(case=case["id"], operation="resolve"):
                    resolved = resolve_address(payload, registry)
                    self.assertEqual([resolved["status"], resolved.get("addressId", resolved.get("reason"))], case["resolve"])
                    if resolved["status"] != "resolved":
                        self.assertNotIn("entrance", resolved)
                        self.assertNotIn("addressId", resolved)
                for options in ({}, merchant):
                    with self.subTest(case=case["id"], operation="checkout" if options else "claim"):
                        if case["claim"] in COUNTRY_BLOCKS:
                            before = pending_requests(registry)
                            with self.assertRaises(CountryScopeError) as denied:
                                start_request(registry, payload, **options)
                            self.assertEqual(denied.exception.code, case["claim"])
                            self.assertEqual(pending_requests(registry), before)
                        else:
                            claim = start_request(registry, payload, **options)
                            row = next(item for item in pending_requests(registry) if item["request_id"] == claim["requestId"])
                            self.assertEqual(row["address_id"] or "pending_review", case["claim"])
