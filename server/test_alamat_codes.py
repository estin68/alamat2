import base64
import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from address_resolver import resolve_address
from address_country import CountryScopeError
from address_checker import check_address
from alamat_codes import (
    ALPHABET, BetaAdmissionError, ClaimConflict, InvalidAlamatCode, Unavailable, approve_checkout,
    claim_photo, claim_preview, confirm_invite, invite_resident, saved_address,
    normalize_code, pending_requests, redeem_checkout, request_status, revoke_resident, start_request,
    review_evidence, submit_entrance_evidence,
)
from entrance_review import EntranceEvidenceError
from import_addresses import import_registry


FIXTURE = Path(__file__).resolve().parent.parent / "test" / "fixtures" / "address-pilot.json"
ADDRESS = {"address": "28 Jalan Murni 3, Taman Seri Murni"}
ADJACENT = {"address": "28A Jalan Murni 3, Taman Seri Murni"}
ORIGIN = "https://shop-a.example"
TEMIANG = {"address": "14 Jalan Desa Temiang 1, Taman Desa Temiang, 70200 Seremban"}


class AlamatCodeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "registry.sqlite"
        self.snapshot = json.loads(FIXTURE.read_text())
        import_registry(self.snapshot, self.path)

    def invite(self, request, resident="resident-a", address_id="demo_28"):
        return invite_resident(self.path, request["requestId"], resident, address_id)

    def start_checkout(self, payload, *, site="shop-a", origin=ORIGIN):
        return start_request(self.path, payload, site=site, origin=origin, merchant_name="Test Shop")

    def test_beta_preview_and_start_require_pilot_coverage_and_keep_gates_distinct(self):
        for payload, status in (
            ({"address": "7 Jalan Merdeka, 30000 Ipoh, Perak"}, "out_of_coverage"),
            ({"address": "14 Taman Desa Temiang 70200 Seremban NSDK"}, "out_of_coverage"),
            ({"address": "28 Jalan Murni 3, Taman Seri Murni, 30000 Ipoh, Perak"}, "needs_correction"),
            ({"address": "Jalan Murni 3, Taman Seri Murni, 43000 Kajang"}, "needs_correction"),
            ({"address": "20 Orchard Road, Singapore 238823", "countryCode": "MY"}, "unsupported_country"),
        ):
            with self.subTest(payload=payload):
                preview = claim_preview(self.path, payload)
                self.assertEqual(preview["status"], status)
                self.assertNotIn("address", preview)
                with self.assertRaises((BetaAdmissionError, CountryScopeError)):
                    start_request(self.path, payload, beta=True)
        for payload, number in ((ADDRESS, "28"), (ADJACENT, "28A")):
            preview = claim_preview(self.path, payload)
            self.assertEqual(preview["status"], "eligible")
            self.assertEqual(preview["address"]["houseNumber"], number)
            self.assertNotIn("alamatCode", preview)
            self.assertNotIn("entrance", preview)
        review = {"address": "28 Jalan Murni 4, Taman Seri Murni, 43000 Kajang, Selangor"}
        self.assertEqual(claim_preview(self.path, review)["status"], "needs_review")
        self.assertEqual(pending_requests(self.path), [])
        request = start_request(self.path, ADDRESS, beta=True)
        self.assertEqual(pending_requests(self.path)[0]["address_id"], "demo_28")
        code, resident = confirm_invite(self.path, self.invite(request))
        checkout = self.start_checkout({"code": code["alamatCode"]})
        approve_checkout(self.path, checkout["viewToken"], resident)
        result = redeem_checkout(self.path, "shop-a", ORIGIN, checkout["checkoutToken"])
        self.assertEqual(result["address"], {
            "houseNumber": "28", "street": "Jalan Murni 3", "locality": "Taman Seri Murni",
            "postcode": "43000", "city": "Kajang", "state": "Selangor", "countryCode": "MY",
        })
        self.assertEqual(result["approachStreet"], "Jalan Belakang")

    def test_only_the_matching_resident_can_get_a_private_entrance_photo(self):
        from PIL import Image

        folder = self.path.parent / "entrances"
        folder.mkdir()
        for index, key, visibility in ((0, "public-key", "public"), (1, "private-key", "resident")):
            self.snapshot["addresses"][index]["verification"]["entranceMedia"] = {
                "assetKey": key, "kind": "photo", "visibility": visibility,
            }
            Image.new("RGB", (1, 1)).save(folder / f"{key}.webp")
        import_registry(self.snapshot, self.path)
        other = {"address": "26 Jalan Murni 3, Taman Seri Murni"}
        with patch.dict("os.environ", {"ALAMAT_ENTRANCE_MEDIA_DIR": str(folder)}):
            self.assertIn("image", claim_preview(self.path, other)["entrancePreview"])
            self.assertNotIn("image", claim_preview(self.path, ADDRESS)["entrancePreview"])
            self.assertNotIn("entranceMedia", resolve_address(ADDRESS, self.path))
            self.assertIsNotNone(claim_photo(self.path, "public-key", None))
            self.assertIsNone(claim_photo(self.path, "private-key", None))
            request = start_request(self.path, ADDRESS, beta=True)
            pending = request_status(self.path, request["viewToken"], None)
            self.assertNotIn("image", pending["entrancePreview"])
            self.assertNotIn("alamatCode", pending)
            claim, owner = confirm_invite(self.path, self.invite(request))
            ready = request_status(self.path, claim["viewToken"], owner)
            self.assertEqual(ready["entrancePreview"]["image"]["url"], "/v1/claim/entrance-media/private-key")
            self.assertEqual(saved_address(self.path, owner)["entrancePreview"], ready["entrancePreview"])
            self.assertIsNotNone(claim_photo(self.path, "private-key", owner))
            second = start_request(self.path, other, beta=True)
            _, wrong_resident = confirm_invite(self.path, self.invite(second, "resident-other", "demo_26"))
            self.assertIsNone(claim_photo(self.path, "private-key", wrong_resident))
            checkout = self.start_checkout({"code": claim["alamatCode"]})
            self.assertNotIn("entrancePreview", request_status(self.path, checkout["viewToken"], owner))
            (folder / "private-key.webp").unlink()
            self.assertIsNone(claim_photo(self.path, "private-key", owner))
            self.assertNotIn("image", saved_address(self.path, owner)["entrancePreview"])

    def test_first_preview_works_before_a_registry_has_been_created(self):
        empty_path = self.path.with_name("new-registry.sqlite")
        preview = claim_preview(empty_path, TEMIANG)
        self.assertEqual(preview["status"], "entrance_details_needed")
        self.assertEqual(preview["address"]["houseNumber"], "14")
        self.assertEqual(claim_preview(empty_path, TEMIANG, allow_street_review=False)["status"], "out_of_coverage")
        self.assertFalse(empty_path.exists())
        empty_path.touch()
        self.assertEqual(claim_preview(empty_path, TEMIANG)["status"], "entrance_details_needed")
        self.assertEqual(empty_path.stat().st_size, 0)

    def test_surveyed_street_can_accept_a_pin_without_confirming_the_entrance(self):
        preview = claim_preview(self.path, TEMIANG)
        self.assertEqual(preview["status"], "entrance_details_needed")
        self.assertEqual(preview["address"]["houseNumber"], "14")
        self.assertNotIn("entrance", preview)
        self.assertNotIn("entrancePreview", preview)
        self.assertEqual(claim_preview(self.path, TEMIANG, allow_street_review=False)["status"], "out_of_coverage")
        for address, status in (
            ("14 Jalan Desa Temiang 1, Taman Desa Temiang, 70200 Kuala Lumpur", "needs_correction"),
            ("14 Jalan Desa Temiang 1, Taman Desa Temiang, 70200 Seremban, Singapore", "unsupported_country"),
            ("14 Jalan Desa Temiang 99, Taman Desa Temiang, 70200 Seremban", "out_of_coverage"),
        ):
            self.assertEqual(claim_preview(self.path, {"address": address})["status"], status)

        request = start_request(self.path, TEMIANG, beta=True)
        view = request["viewToken"]
        status = request_status(self.path, view, None)
        self.assertEqual(status["status"], "entrance_details_needed")
        matched = [line for line in status["streetMap"]["roads"] if line["target"]]
        self.assertTrue(matched)
        self.assertEqual({line["name"] for line in matched}, {"Jalan Desa Temiang 1"})
        location = status["streetMap"]["location"]
        self.assertEqual(location["kind"], "street_reference")
        self.assertEqual(location["houseNumber"], "10")
        self.assertEqual(location["observedAt"], "2025-03")
        self.assertIn("focusBounds", status["streetMap"])
        self.assertNotIn("entrance", status)
        for other in ("14 Jalan Desa Temiang 2", "40 Jalan Desa Temiang 1"):
            other_request = start_request(self.path, {"address": other + ", Taman Desa Temiang, 70200 Seremban"}, beta=True)
            other_map = request_status(self.path, other_request["viewToken"], None)["streetMap"]
            self.assertNotIn("location", other_map)
            self.assertNotIn("focusBounds", other_map)
        self.assertEqual(pending_requests(self.path), [])
        with self.assertRaises(EntranceEvidenceError):
            submit_entrance_evidence(self.path, {"viewToken": view, "pin": {"lat": 1.293, "lng": 103.852}}, None)
        with self.assertRaises(Unavailable):
            submit_entrance_evidence(self.path, {"viewToken": "x" * 43, "pin": {"lat": 2.7598, "lng": 101.9353}}, None)
        pin = {"lat": 2.7598, "lng": 101.9353}
        with patch("entrance_review.survey_area", return_value=(None, [], [], [], [])), self.assertRaises(EntranceEvidenceError):
            submit_entrance_evidence(self.path, {"viewToken": view, "pin": pin}, None)
        result = submit_entrance_evidence(self.path, {"viewToken": view, "pin": pin}, None)
        self.assertEqual(result["status"], "pending_review")
        self.assertEqual(result["entranceEvidence"], "pin")
        self.assertNotIn("alamatCode", result)
        self.assertNotIn("entrance", result)
        self.assertEqual(request_status(self.path, view, None), result)
        self.assertEqual(pending_requests(self.path)[0]["entrance_evidence"], "pin")
        self.assertEqual(review_evidence(self.path, request["requestId"]), (preview["address"], pin, None))
        self.assertEqual(submit_entrance_evidence(self.path, {"viewToken": view, "pin": pin}, None), result)
        with self.assertRaises(ClaimConflict):
            self.invite(request)

    def test_entrance_photo_is_private_cleaned_and_kept_until_review(self):
        from PIL import Image

        request = start_request(self.path, TEMIANG, beta=True)
        view = request["viewToken"]
        with self.assertRaises(EntranceEvidenceError):
            submit_entrance_evidence(self.path, {"viewToken": view, "photo": "PGh0bWw+"}, None)
        self.assertEqual(request_status(self.path, view, None)["status"], "entrance_details_needed")
        image = Image.new("RGB", (80, 50))
        exif = image.getexif()
        exif[270] = "Private device metadata"
        source = BytesIO()
        image.save(source, "JPEG", exif=exif)

        result = submit_entrance_evidence(self.path, {
            "viewToken": view, "photo": base64.b64encode(source.getvalue()).decode(),
        }, None)
        self.assertEqual(result["entranceEvidence"], "photo")
        self.assertNotIn("photo", result)
        self.assertNotIn("entrancePreview", result)
        _, pin, photo = review_evidence(self.path, request["requestId"])
        self.assertIsNone(pin)
        with Image.open(BytesIO(photo)) as saved:
            self.assertEqual(saved.format, "WEBP")
            self.assertEqual(saved.size, (80, 50))
            self.assertFalse(saved.getexif())

        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE alamat_requests SET expires_at = 0 WHERE request_id = ?", (request["requestId"],))
        with self.assertRaises(Unavailable):
            review_evidence(self.path, request["requestId"])
        start_request(self.path, ADDRESS, beta=True)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM alamat_entrance_reviews").fetchone()[0], 0)

    def test_survey_evidence_waits_for_the_exact_verified_entrance_after_import(self):
        path = self.path.with_name("temiang.sqlite")
        address = {"addressId": "temiang-test-14", "houseNumber": "14", "street": "Jalan Desa Temiang 1"}
        snapshot = {
            "coverage": {"locality": "Taman Desa Temiang", "postcode": "70200"},
            "streets": [{"name": address["street"]}],
            "addresses": [address],
        }
        import_registry(snapshot, path)
        self.assertEqual(claim_preview(path, TEMIANG)["status"], "entrance_details_needed")
        request = start_request(path, TEMIANG, beta=True)
        test_pin = {"lat": 2.7598, "lng": 101.9353}
        submit_entrance_evidence(path, {"viewToken": request["viewToken"], "pin": test_pin}, None)
        with self.assertRaises(ClaimConflict):
            invite_resident(path, request["requestId"], "test-resident", address["addressId"])
        address["verification"] = {"entrance": test_pin, "approachStreet": address["street"],
                                   "evidence": {"source": "field_check", "checkedAt": "2026-11-27T00:00:00Z"}}
        import_registry(snapshot, path)
        preview = claim_preview(path, TEMIANG)
        self.assertEqual(preview["status"], "eligible")
        self.assertNotIn("streetMap", preview)
        invite = invite_resident(path, request["requestId"], "test-resident", address["addressId"])
        claim, session = confirm_invite(path, invite)
        ready = request_status(path, claim["viewToken"], session)
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(ready["streetMap"]["location"], {
            "kind": "verified_entrance", "houseNumber": "14", "coordinates": [test_pin["lng"], test_pin["lat"]],
        })
        self.assertEqual(saved_address(path, session)["streetMap"], ready["streetMap"])
        self.assertNotIn("streetMap", request_status(path, claim["viewToken"], None))
        with self.assertRaises(Unavailable):
            review_evidence(path, request["requestId"])

    def test_survey_evidence_can_be_approved_and_mapped_using_imported_aliases(self):
        path = self.path.with_name("temiang.sqlite")
        request = start_request(path, TEMIANG, beta=True)
        pin = {"lat": 2.7598, "lng": 101.9353}
        submit_entrance_evidence(path, {"viewToken": request["viewToken"], "pin": pin}, None)
        street = "Jalan Temiang Satu"
        check = {"source": "field_check", "checkedAt": "2026-11-27T00:00:00Z"}
        import_registry({
            "coverage": {"locality": "Tmn Desa Temiang", "aliases": ["Taman Desa Temiang"], "postcode": "70200"},
            "streets": [{"name": street, "aliases": ["Jalan Desa Temiang 1"]}],
            "addresses": [
                {"addressId": f"test-{number}", "street": street, "houseNumber": number,
                 "verification": {"entrance": point, "approachStreet": street, "evidence": check}}
                for number, point in (("14", pin), ("16", {**pin, "lng": pin["lng"] + .00004}))
            ],
        }, path)
        self.assertEqual(claim_preview(path, TEMIANG)["status"], "eligible")
        with self.assertRaises(ClaimConflict):
            invite_resident(path, request["requestId"], "resident", "test-16")
        invite = invite_resident(path, request["requestId"], "resident", "test-14")
        claim, session = confirm_invite(path, invite)
        home = saved_address(path, session)
        self.assertEqual(home["alamatCode"], claim["alamatCode"])
        self.assertEqual(home["streetMap"]["location"], {
            "kind": "verified_entrance", "houseNumber": "14", "coordinates": [pin["lng"], pin["lat"]],
        })
        self.assertEqual({road["name"] for road in home["streetMap"]["roads"] if road["target"]}, {"Jalan Desa Temiang 1"})
        self.assertEqual(request_status(path, claim["viewToken"], session)["streetMap"], home["streetMap"])

    def test_new_codes_reject_every_single_character_replacement(self):
        sample = "ALM-1234-5678-M"
        self.assertEqual(normalize_code("alm12345678m"), sample)
        for index, symbol in enumerate(sample):
            if index < 4 or symbol == "-":
                continue
            for alternate in ALPHABET.replace(symbol, ""):
                typo = sample[:index] + alternate + sample[index + 1:]
                with self.subTest(index=index, alternate=alternate), self.assertRaises(InvalidAlamatCode) as error:
                    normalize_code(typo)
                self.assertEqual(error.exception.code, "invalid_code_checksum")
        with self.assertRaises(InvalidAlamatCode):
            self.start_checkout({"code": "ALM-1234-5678-N"})
        self.assertEqual(pending_requests(self.path), [])

    def test_legacy_code_keeps_working_and_a_different_valid_code_needs_its_own_resident(self):
        legacy = "ALM-1234-5678"
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO alamat_codes VALUES (?, ?, ?, ?)", ("demo_28", legacy, "Jalan Murni 3", "28"))
        first = start_request(self.path, ADDRESS)
        old, old_session = confirm_invite(self.path, self.invite(first))
        self.assertEqual(old["alamatCode"], legacy)
        self.assertEqual(resolve_address(ADDRESS, self.path)["alamatCode"], legacy)
        old_checkout = self.start_checkout({"code": "alm 1234 5678"})
        approve_checkout(self.path, old_checkout["viewToken"], old_session)
        self.assertEqual(redeem_checkout(self.path, "shop-a", ORIGIN, old_checkout["checkoutToken"])["alamatCode"], legacy)

        second = start_request(self.path, ADJACENT)
        with patch("alamat_codes.random_code", side_effect=["ALM-1234-5678-M", "ALM-1234-5679-3"]):
            new, new_session = confirm_invite(self.path, self.invite(second, "resident-b", "demo_28a"))
        self.assertEqual(new["alamatCode"], "ALM-1234-5679-3")
        other_checkout = self.start_checkout({"code": new["alamatCode"]})
        preview = request_status(self.path, other_checkout["viewToken"], old_session)
        self.assertEqual(preview["status"], "pending_review")
        self.assertNotIn("address", preview)
        self.assertNotIn("entrance", preview)
        with self.assertRaises(Unavailable):
            approve_checkout(self.path, other_checkout["viewToken"], old_session)
        self.assertEqual(redeem_checkout(self.path, "shop-a", ORIGIN, other_checkout["checkoutToken"]), {"status": "pending"})
        approve_checkout(self.path, other_checkout["viewToken"], new_session)
        shipped = redeem_checkout(self.path, "shop-a", ORIGIN, other_checkout["checkoutToken"])
        self.assertEqual(shipped["alamatCode"], new["alamatCode"])
        self.assertEqual(shipped["address"]["houseNumber"], "28A")

    def test_verified_household_gets_one_code_and_each_resident_can_claim_one_entrance(self):
        first = start_request(self.path, ADDRESS)
        second = start_request(self.path, ADDRESS)
        original = request_status(self.path, first["viewToken"], None)
        self.assertEqual(set(original), {"requestId", "status", "merchantName", "entrancePreview"})
        self.assertEqual(original["entrancePreview"]["address"]["houseNumber"], "28")
        first_invite = self.invite(first)
        second_invite = self.invite(second, resident="resident-b")
        with ThreadPoolExecutor(max_workers=2) as workers:
            users = list(workers.map(lambda invite: confirm_invite(self.path, invite), (first_invite, second_invite)))
        first_claim, first_session = users[0]
        self.assertRegex(first_claim["alamatCode"], r"^ALM-[0-9A-Z]{4}-[0-9A-Z]{4}-[0-9A-Z]$")
        self.assertEqual(normalize_code(first_claim["alamatCode"]), first_claim["alamatCode"])
        self.assertEqual(first_claim["alamatCode"], users[1][0]["alamatCode"])
        self.assertEqual(resolve_address(ADDRESS, self.path)["alamatCode"], first_claim["alamatCode"])
        self.assertEqual(request_status(self.path, first_claim["viewToken"], first_session)["status"], "ready")
        with self.assertRaises(Unavailable):
            confirm_invite(self.path, first_invite)
        adjacent = start_request(self.path, ADJACENT)
        with self.assertRaises(ClaimConflict):
            self.invite(adjacent, address_id="demo_28a")

    def test_collision_retry_and_reimport_preserve_code_and_reserve_removed_ids(self):
        first = start_request(self.path, ADDRESS)
        second = start_request(self.path, ADJACENT)
        a = self.invite(first)
        b = self.invite(second, "resident-b", "demo_28a")
        with patch("alamat_codes.random_code", side_effect=["ALM-1234-5678-M", "ALM-1234-5678-M", "ALM-1234-5679-3"]):
            claim, _ = confirm_invite(self.path, a)
            other, _ = confirm_invite(self.path, b)
        self.assertNotEqual(claim["alamatCode"], other["alamatCode"])
        record = next(row for row in self.snapshot["addresses"] if row["addressId"] == "demo_28")
        record["verification"]["approachStreet"] = "A corrected approach"
        import_registry(self.snapshot, self.path)
        updated = resolve_address(ADDRESS, self.path)
        self.assertEqual(updated["alamatCode"], claim["alamatCode"])
        self.assertEqual(updated["approachStreet"], "A corrected approach")
        self.snapshot["addresses"].remove(record)
        import_registry(self.snapshot, self.path)
        record["houseNumber"] = "20"
        self.snapshot["addresses"].append(record)
        with self.assertRaises(ValueError):
            import_registry(self.snapshot, self.path)
        record["houseNumber"] = "28"
        import_registry(self.snapshot, self.path)
        self.assertEqual(resolve_address(ADDRESS, self.path)["alamatCode"], claim["alamatCode"])

    def test_reimport_keeps_the_issued_id_when_a_door_disappears_and_returns(self):
        request = start_request(self.path, ADDRESS)
        claim, session = confirm_invite(self.path, self.invite(request))
        record = next(row for row in self.snapshot["addresses"] if row["addressId"] == "demo_28")
        record["addressId"] = "replacement"
        with self.assertRaisesRegex(ValueError, "issued addressId"):
            import_registry(self.snapshot, self.path)
        self.assertEqual(saved_address(self.path, session)["alamatCode"], claim["alamatCode"])

        self.snapshot["addresses"].remove(record)
        import_registry(self.snapshot, self.path)
        self.snapshot["addresses"].append(record)
        with self.assertRaisesRegex(ValueError, "issued addressId"):
            import_registry(self.snapshot, self.path)
        record["addressId"] = "demo_28"
        import_registry(self.snapshot, self.path)
        self.assertEqual(resolve_address(ADDRESS, self.path)["alamatCode"], claim["alamatCode"])

    def test_saved_address_checkout_remains_bound_to_the_approved_door(self):
        first = start_request(self.path, ADDRESS)
        _, owner = confirm_invite(self.path, self.invite(first))
        adjacent = start_request(self.path, ADJACENT)
        _, neighbour = confirm_invite(self.path, self.invite(adjacent, "neighbour", "demo_28a"))
        view = self.start_checkout({})["viewToken"]
        self.assertEqual(request_status(self.path, view, neighbour)["status"], "ready")
        approve_checkout(self.path, view, owner)
        self.assertEqual(request_status(self.path, view, owner)["status"], "approved")
        other = request_status(self.path, view, neighbour)
        self.assertEqual(other["status"], "pending_review")
        self.assertNotIn("entrance", other)

    def test_removed_unissued_entrance_requires_a_new_operator_review(self):
        request = start_request(self.path, ADDRESS)
        invitation = self.invite(request)
        record = next(row for row in self.snapshot["addresses"] if row["addressId"] == "demo_28")
        self.snapshot["addresses"].remove(record)
        import_registry(self.snapshot, self.path)
        self.snapshot["addresses"].append({**record, "houseNumber": "30"})
        import_registry(self.snapshot, self.path)
        self.assertIsNone(pending_requests(self.path)[0]["address_id"])
        self.assertNotIn("entrancePreview", request_status(self.path, request["viewToken"], None))
        with self.assertRaises(Unavailable):
            confirm_invite(self.path, invitation)

    def test_checkout_requires_consent_and_redeems_one_time_for_matching_origin_and_site(self):
        request = self.start_checkout(ADDRESS)
        claim, session = confirm_invite(self.path, self.invite(request))
        merchant_token = request["checkoutToken"]
        with self.assertRaises(Unavailable):
            approve_checkout(self.path, claim["viewToken"], None)
        self.assertEqual(redeem_checkout(self.path, "shop-a", ORIGIN, merchant_token), {"status": "pending"})
        approve_checkout(self.path, claim["viewToken"], session)
        for site, origin in (("shop-b", ORIGIN), ("shop-a", "https://other.example")):
            with self.assertRaises(Unavailable):
                redeem_checkout(self.path, site, origin, merchant_token)
        released = redeem_checkout(self.path, "shop-a", ORIGIN, merchant_token)
        self.assertEqual(released["alamatCode"], claim["alamatCode"])
        self.assertEqual(released["address"]["houseNumber"], "28")
        self.assertEqual(released["approachStreet"], "Jalan Belakang")
        self.assertEqual(released["checkoutRef"], request["requestId"])
        with self.assertRaises(Unavailable):
            redeem_checkout(self.path, "shop-a", ORIGIN, merchant_token)
        second = self.start_checkout({"code": released["alamatCode"].lower()}, site="shop-b")
        self.assertEqual(redeem_checkout(self.path, "shop-b", ORIGIN, second["checkoutToken"]), {"status": "pending"})
        self.assertEqual(request_status(self.path, second["viewToken"], None)["status"], "pending_review")
        approve_checkout(self.path, second["viewToken"], session)
        self.assertEqual(redeem_checkout(self.path, "shop-b", ORIGIN, second["checkoutToken"])["alamatCode"],
                         released["alamatCode"])

    def test_expired_or_suspended_grants_do_not_release_location(self):
        request = self.start_checkout(ADDRESS)
        claim, session = confirm_invite(self.path, self.invite(request))
        with patch("alamat_codes.time", return_value=1_500_000_000):
            approve_checkout(self.path, claim["viewToken"], session)
        with self.assertRaises(Unavailable):
            redeem_checkout(self.path, "shop-a", ORIGIN, request["checkoutToken"])
        next_checkout = self.start_checkout({})
        approve_checkout(self.path, next_checkout["viewToken"], session)
        record = next(row for row in self.snapshot["addresses"] if row["addressId"] == "demo_28")
        record.pop("verification")
        import_registry(self.snapshot, self.path)
        with self.assertRaises(Unavailable):
            redeem_checkout(self.path, "shop-a", ORIGIN, next_checkout["checkoutToken"])
        revoke_resident(self.path, "resident-a")
        self.assertEqual(request_status(self.path, claim["viewToken"], session)["status"], "pending_review")

    def test_unmatched_address_is_kept_for_review(self):
        original = {"address": "24 Jalan Besar, Ipoh, Perak, Malaysia"}
        request = start_request(self.path, original)
        pending, = pending_requests(self.path)
        self.assertEqual(pending["input"], original["address"])
        self.assertEqual(pending["request_id"], request["requestId"])
        self.assertIsNone(pending["address_id"])
        with self.assertRaises(ClaimConflict):
            self.invite(request, address_id="demo_28_other_street")

    def test_claim_keeps_conflicting_or_missing_pilot_area_unmatched(self):
        for payload, expected in (
            ({"address": "28 Jalan Murni 3", "city": "Ipoh"}, "pilot_city_mismatch"),
            ({**ADDRESS, "state": "Perak"}, "pilot_state_mismatch"),
            ({"address": "28 Jalan Murni 3", "city": "Kajang", "state": "Selangor"}, "missing_pilot_area"),
        ):
            with self.subTest(payload=payload):
                checked = check_address(payload, self.path, None)
                self.assertEqual(checked["issues"][0]["code"], expected)
                request = self.start_checkout(payload)
                draft = next(row for row in pending_requests(self.path) if row["request_id"] == request["requestId"])
                self.assertIsNone(draft["address_id"])
        matching = self.start_checkout({**ADDRESS, "city": "Kajang", "state": "Selangor"})
        draft = next(row for row in pending_requests(self.path) if row["request_id"] == matching["requestId"])
        self.assertEqual(draft["address_id"], "demo_28")

    def test_unlisted_postcode_still_conflicts_with_the_known_pilot_area(self):
        payload = {"address": "28 Jalan Murni 3, Taman Seri Murni, 99999 Kajang, Selangor"}
        checked = check_address(payload, self.path, None)
        self.assertEqual(checked["status"], "fix")
        self.assertEqual([issue["code"] for issue in checked["issues"]], ["conflicting_postcode"])
        request = self.start_checkout(payload)
        pending, = pending_requests(self.path)
        self.assertEqual(pending["request_id"], request["requestId"])
        self.assertIsNone(pending["address_id"])

    def test_verified_resident_can_recover_from_code_only_checkout_in_new_browser(self):
        first = start_request(self.path, ADDRESS)
        original, _ = confirm_invite(self.path, self.invite(first))
        checkout = self.start_checkout({"code": original["alamatCode"]})
        status = request_status(self.path, checkout["viewToken"], None)
        self.assertEqual(status["status"], "pending_review")
        self.assertIn(checkout["requestId"], {row["request_id"] for row in pending_requests(self.path)})
        with self.assertRaises(ClaimConflict):
            self.invite(checkout, resident="not-previously-verified")
        recovered, new_session = confirm_invite(self.path, self.invite(checkout))
        self.assertEqual(recovered["alamatCode"], original["alamatCode"])
        self.assertEqual(redeem_checkout(self.path, "shop-a", ORIGIN, checkout["checkoutToken"]), {"status": "pending"})
        approve_checkout(self.path, recovered["viewToken"], new_session)
        self.assertEqual(redeem_checkout(self.path, "shop-a", ORIGIN, checkout["checkoutToken"])["alamatCode"],
                         original["alamatCode"])

    def test_foreign_and_country_unverified_addresses_do_not_create_claims(self):
        for payload, code in (
            ({"address": "10 Orchard Road, Singapore 238823", "countryCode": "MY"}, "unsupported_country"),
            ({"address": "5 Main Street, New York, 10000"}, "country_unverified"),
            ({"address": "170 Jalan Besar, 208851, Malaysia", "countryCode": "MY"}, "country_unverified"),
            ({"address": "350 5th Avenue, New York, NY 10118, Malaysia", "countryCode": "MY"}, "country_unverified"),
        ):
            for call in (lambda: start_request(self.path, payload), lambda: self.start_checkout(payload)):
                with self.assertRaises(CountryScopeError) as error:
                    call()
                self.assertEqual(error.exception.code, code)
        self.assertEqual(pending_requests(self.path), [])
