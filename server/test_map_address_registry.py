import json
import os
import sqlite3
import unittest
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image
from shapely.geometry import box

from address_resolver import resolve_address
from address_photo_evidence import read_and_store_plate, uploaded_plate
from alamat_codes import (
    ClaimConflict, Unavailable, approve_checkout, claim_photo, claim_preview, confirm_invite, invite_resident, redeem_checkout,
    request_status, saved_address, start_request, update_delivery_details,
)
from import_addresses import import_registry
from map_address_photos import search_address_photos
from map_address_registry import list_map_addresses, revoke_photo_review_entrance, save_map_entrance, saved_map_entrance
from map_address_search import search_map_address
from street_review import register_batch, save_feedback


class MapAddressRegistryTests(unittest.TestCase):
    entry = {"street": "Jalan Desa Temiang 3", "houseNumber": "989",
             "entrance": {"lng": 101.934571, "lat": 2.760874}}
    address = {"address": "989 Jalan Desa Temiang 3, Taman Desa Temiang, 70200 Seremban"}

    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.path = Path(folder) / "registry.sqlite3"
        self.enterContext(patch.dict(os.environ, {"ALAMAT_ADDRESS_DB": str(self.path)}))

    def import_checked_gate(self, verification):
        import_registry({
            "coverage": {"locality": "Taman Desa Temiang", "postcode": "70200"},
            "streets": [{"name": self.entry["street"]}],
            "addresses": [{
                "addressId": "field-checked", "street": self.entry["street"], "houseNumber": self.entry["houseNumber"],
                "verification": {"entrance": self.entry["entrance"], "approachStreet": self.entry["street"],
                                 "evidence": {"source": "field_check", "checkedAt": "2026-01-02T03:04:05Z"}, **verification},
            }],
        }, self.path)

    def test_verified_map_record_is_reused_by_search_and_two_residents_get_the_same_code(self):
        saved = save_map_entrance(self.entry, self.path)
        self.assertEqual(save_map_entrance(self.entry, self.path)["addressId"], saved["addressId"])
        found = search_address_photos({"street": self.entry["street"], "houseNumber": "989", "postcode": "70200"})
        self.assertEqual((found["status"], found["scanned"], found["entrance"]), ("verified", 0, self.entry["entrance"]))
        self.assertNotIn("alamatCode", resolve_address(self.address, self.path))
        candidate, = search_map_address({"address": "987 Jalan Desa Temiang 3, 70200"})["candidates"]
        self.assertIn({"number": "989", "source": "verified", "point": [101.934571, 2.760874]},
                      candidate["entranceReferences"])

        codes = []
        for resident in ("first-resident", "second-resident"):
            request = start_request(self.path, self.address, beta=True)
            invite = invite_resident(self.path, request["requestId"], resident, saved["addressId"])
            result, _ = confirm_invite(self.path, invite)
            codes.append(result["alamatCode"])
        self.assertEqual(codes[0], codes[1])
        correction = {**self.entry, "entrance": {"lng": 101.934572, "lat": 2.760874}}
        self.assertEqual(save_map_entrance(correction, self.path)["addressId"], saved["addressId"])
        updated = resolve_address(self.address, self.path)
        self.assertEqual((updated["alamatCode"], updated["entrance"]), (codes[0], correction["entrance"]))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM alamat_codes").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM addresses").fetchone()[0], 1)

    def test_conflicts_leave_the_saved_address_usable(self):
        saved = save_map_entrance(self.entry, self.path)
        with self.assertRaises(ClaimConflict):
            save_map_entrance({**self.entry, "houseNumber": "990"}, self.path)
        with self.assertRaises(ClaimConflict):
            save_map_entrance({**self.entry, "entrance": {"lng": 101.93452, "lat": 2.76088}}, self.path)
        self.assertEqual(resolve_address(self.address, self.path)["addressId"], saved["addressId"])

    def test_photo_review_pin_is_reversible_and_independent_views_can_replace_its_proof(self):
        viewpoint = {"pano": "reviewed-view", "point": {"lng": 101.93457, "lat": 2.7610},
                     "heading": 180, "pitch": -6, "zoom": 2}
        review = {"jobId": "review-job", "photoId": "photo-68", "method": "operator_photo_feedback",
                  "literal": "989", "candidateId": "house-1", "evidence": []}
        saved = save_map_entrance({**self.entry, "viewpoint": viewpoint}, self.path, survey_proof=review)
        with sqlite3.connect(self.path) as db:
            checked = json.loads(db.execute("SELECT verification FROM addresses WHERE id=?",
                                            (saved["addressId"],)).fetchone()[0])
        self.assertEqual((checked["recordedVia"], checked["evidence"]["source"]),
                         ("map_review", "reviewed_imagery"))
        self.assertEqual(revoke_photo_review_entrance(self.path, "review-job", "photo-68"), 1)
        self.assertEqual(list_map_addresses({}, self.path)["records"], [])

        save_map_entrance({**self.entry, "viewpoint": viewpoint}, self.path, survey_proof=review)
        independent = {**review, "method": "google_independent_views", "jobId": "independent-job"}
        save_map_entrance({**self.entry, "viewpoint": viewpoint}, self.path, survey_proof=independent)
        self.assertEqual(revoke_photo_review_entrance(self.path, "review-job", "photo-68"), 0)
        with sqlite3.connect(self.path) as db:
            checked = json.loads(db.execute("SELECT verification FROM addresses WHERE id=?",
                                            (saved["addressId"],)).fetchone()[0])
        self.assertEqual((checked["recordedVia"], checked["evidence"]["source"],
                          checked["surveyProof"]["method"]),
                         ("dual_view", "google_street_survey", "google_independent_views"))

    def test_photo_review_cannot_replace_or_revoke_a_previously_checked_entrance(self):
        original = save_map_entrance(self.entry, self.path)
        review = {"jobId": "review-job", "photoId": "photo-989", "method": "operator_photo_feedback",
                  "literal": "989", "candidateId": "house-1", "evidence": [{"plate": {"digest": "test"}}]}
        viewpoint = {"pano": "reviewed-view", "point": {"lng": 101.93457, "lat": 2.7610},
                     "heading": 180, "pitch": -6, "zoom": 2}
        result = save_map_entrance({**self.entry, "viewpoint": viewpoint}, self.path, survey_proof=review)
        self.assertEqual(result["addressId"], original["addressId"])
        self.assertEqual(revoke_photo_review_entrance(self.path, "review-job", "photo-989"), 0)
        with sqlite3.connect(self.path) as db:
            checked = json.loads(db.execute("SELECT verification FROM addresses WHERE id=?",
                                            (original["addressId"],)).fetchone()[0])
        self.assertNotIn("surveyProof", checked)
        self.assertEqual(checked["evidence"]["source"], "reviewed_imagery")

    def test_survey_boundary_is_checked_on_persisted_coordinates(self):
        position = {**self.entry["entrance"], "lng": 101.93457149}
        boundary = box(101.9345713, 2.76085, 101.93460, 2.76090)
        result = save_map_entrance({**self.entry, "entrance": position}, self.path, boundary=boundary)
        self.assertEqual(result, {"status": "outside_boundary"})
        self.assertFalse(self.path.exists())

    def test_resaving_the_same_entrance_preserves_the_verified_delivery_approach(self):
        approach = "Jalan Belakang"
        precise_gate = {"lng": 101.9345714, "lat": 2.7608737}
        self.import_checked_gate({"entrance": precise_gate, "approachStreet": approach})
        resident_request = start_request(self.path, self.address, beta=True)
        invite = invite_resident(self.path, resident_request["requestId"], "resident", "field-checked")
        claim, session = confirm_invite(self.path, invite)
        details = {"recognitionHint": "Blue post by the side gate.", "handoffNotes": "Use the side gate by the blue post."}
        update_delivery_details(self.path, details, session)
        origin = "https://shop.example"
        checkout = start_request(self.path, {"code": claim["alamatCode"]}, site="shop", origin=origin)
        approve_checkout(self.path, checkout["viewToken"], session)

        with patch("map_address_registry.datetime") as clock:
            clock.now.return_value = datetime(2026, 1, 4, tzinfo=UTC)
            saved = save_map_entrance(self.entry, self.path)
        self.assertEqual((saved["addressId"], saved["entrance"]), ("field-checked", precise_gate))
        self.assertEqual(resolve_address(self.address, self.path)["approachStreet"], approach)
        delivery = redeem_checkout(self.path, "shop", origin, checkout["checkoutToken"])
        self.assertEqual((delivery["entrance"], delivery["approachStreet"]), (precise_gate, approach))
        self.assertEqual(delivery["deliveryDetails"], details)
        corrected = {**precise_gate, "lng": precise_gate["lng"] - .00004}
        self.import_checked_gate({
            "entrance": corrected, "approachStreet": approach,
            "evidence": {"source": "field_check", "checkedAt": "2026-01-03T03:04:05Z"},
        })
        self.assertEqual(resolve_address(self.address, self.path)["entrance"], corrected)

    def test_correcting_a_gate_retires_its_old_public_photo(self):
        folder = self.path.parent
        Image.new("RGB", (32, 32), "blue").save(folder / "former-gate.webp")
        self.import_checked_gate({"entranceMedia": {"assetKey": "former-gate", "kind": "photo", "visibility": "public"}})
        with patch.dict(os.environ, {"ALAMAT_ENTRANCE_MEDIA_DIR": str(folder)}):
            self.assertIn("image", claim_preview(self.path, self.address)["entrancePreview"])
            save_map_entrance(self.entry, self.path)
            self.assertIn("image", claim_preview(self.path, self.address)["entrancePreview"])
            moved = {**self.entry["entrance"], "lng": self.entry["entrance"]["lng"] - .00004}
            save_map_entrance({**self.entry, "entrance": moved, "addressId": "field-checked"}, self.path)
            self.assertNotIn("image", claim_preview(self.path, self.address)["entrancePreview"])
            self.assertIsNone(claim_photo(self.path, "former-gate", None))

    def test_a_corrected_gate_keeps_its_previous_upload_archived(self):
        scope = {"postcode": "70200", "locality": "Taman Desa Temiang",
                 "street": self.entry["street"], "houseNumber": self.entry["houseNumber"]}
        photo = Image.new("RGB", (120, 100), "blue")
        mark = {"text": "989", "surface": "pillar", "agrees": True, "box": (30, 30, 65, 55), "crop": photo,
                "appearance": {"recognitionHint": "Old blue gate."}}
        corrected = {**self.entry, "entrance": {**self.entry["entrance"], "lng": self.entry["entrance"]["lng"] - .00004}}
        age = {"source": "field_check", "checkedAt": "2026-01-01T00:00:00Z"}
        address_id = "field-checked"
        verified = {"entrance": self.entry["entrance"], "approachStreet": scope["street"], "evidence": age}

        def snapshot(verification):
            return {
                "coverage": {"locality": scope["locality"], "postcode": scope["postcode"]},
                "streets": [{"name": scope["street"]}],
                "addresses": [{"addressId": address_id, "street": scope["street"],
                               "houseNumber": scope["houseNumber"], "verification": verification}],
            }

        for correction in ("map", "import", "clear_and_import"):
            with self.subTest(correction=correction):
                path = self.path.with_name(f"{correction}.sqlite3")
                import_registry(snapshot(verified), path)
                with patch("address_photo_evidence.blind_transcribe", return_value=mark) as vision:
                    old = read_and_store_plate(path, photo, "test", scope)["plate"]
                    self.assertEqual(saved_map_entrance({"addressId": address_id}, path)["facade"], old)
                    if correction == "map":
                        save_map_entrance({**corrected, "addressId": address_id}, path)
                    else:
                        if correction == "clear_and_import":
                            import_registry(snapshot(None), path)
                            self.assertEqual(resolve_address(self.address, path)["status"], "needs_verification")
                        import_registry(snapshot({
                            **verified, "entrance": corrected["entrance"],
                            "evidence": {**age, "checkedAt": "2026-01-02T00:00:00Z"},
                        }), path)
                    self.assertIsNone(uploaded_plate(path, scope["postcode"], scope["locality"], scope["street"], scope["houseNumber"]))
                    self.assertEqual(read_and_store_plate(path, photo, "", scope), {"status": "archived"})
                    vision.assert_called_once()
                    save_map_entrance(corrected, path)
                    self.assertIsNone(saved_map_entrance({"addressId": address_id}, path)["facade"])
                    with closing(sqlite3.connect(path)) as db:
                        self.assertEqual(db.execute("SELECT photo_id FROM address_photo_history").fetchall(), [(old["photoId"],)])

    def test_recognition_hint_and_resident_note_follow_one_authorized_delivery(self):
        auto = {"recognitionHint": "Look for the blue fascia above the shutters."}
        saved = save_map_entrance(self.entry, self.path, facade={"appearance": auto})
        self.assertEqual(saved_map_entrance({"addressId": saved["addressId"]}, self.path)["facade"]["appearance"], auto)
        request = start_request(self.path, self.address, beta=True)
        invite = invite_resident(self.path, request["requestId"], "resident", saved["addressId"])
        claim, session = confirm_invite(self.path, invite)
        self.assertEqual(saved_address(self.path, session)["deliveryDetails"], auto)
        details = {"recognitionHint": "White pillar with a red sign.", "handoffNotes": "Use the side gate."}
        with self.assertRaises(Unavailable):
            update_delivery_details(self.path, details, None)
        update_delivery_details(self.path, details, session)
        self.assertNotIn("deliveryDetails", resolve_address(self.address, self.path))
        checkout = start_request(self.path, {"code": claim["alamatCode"]}, site="shop", origin="https://shop.example")
        self.assertNotIn("deliveryDetails", request_status(self.path, checkout["viewToken"], None))
        approve_checkout(self.path, checkout["viewToken"], session)
        delivery = redeem_checkout(self.path, "shop", "https://shop.example", checkout["checkoutToken"])
        self.assertEqual(delivery["entrance"], self.entry["entrance"])
        self.assertEqual(delivery["approachStreet"], self.entry["street"])
        self.assertEqual(delivery["deliveryDetails"], details)
        with self.assertRaises(Unavailable):
            redeem_checkout(self.path, "shop", "https://shop.example", checkout["checkoutToken"])
        next_checkout = start_request(self.path, {"code": claim["alamatCode"]}, site="shop", origin="https://shop.example")
        approve_checkout(self.path, next_checkout["viewToken"], session)
        save_map_entrance({**self.entry, "addressId": saved["addressId"],
                           "entrance": {"lng": 101.93457, "lat": 2.76085}}, self.path)
        with self.assertRaises(Unavailable):
            redeem_checkout(self.path, "shop", "https://shop.example", next_checkout["checkoutToken"])

    def test_reviewed_map_address_survives_reimport(self):
        saved = save_map_entrance(self.entry, self.path)
        snapshot = {
            "coverage": {"locality": "Taman Desa Temiang", "postcode": "70200"},
            "streets": [{"name": "Jalan Desa Temiang 1"}], "addresses": [],
        }
        import_registry(snapshot, self.path)
        self.assertEqual(resolve_address(self.address, self.path)["addressId"], saved["addressId"])
        renamed = "Jalan Temiang Tiga"
        snapshot["streets"] = [{"name": renamed, "aliases": [self.entry["street"]]}]
        import_registry(snapshot, self.path)
        resolved = resolve_address(self.address, self.path)
        self.assertEqual(resolved["addressId"], saved["addressId"])
        self.assertEqual(resolved["address"]["street"], renamed)

    def test_saving_an_omitted_issued_door_reuses_its_id_across_street_spellings(self):
        snapshot = {
            "coverage": {"locality": "Taman Desa Temiang", "postcode": "70200"},
            "streets": [{"name": "Jln Desa Temiang 3"}],
            "addresses": [{"addressId": "issued-gate", "street": self.entry["street"], "houseNumber": "989",
                           "verification": {"entrance": self.entry["entrance"], "approachStreet": self.entry["street"],
                                            "evidence": {"source": "field_check", "checkedAt": "2026-01-01T00:00:00Z"}}}],
        }
        import_registry(snapshot, self.path)
        request = start_request(self.path, self.address, beta=True)
        invite = invite_resident(self.path, request["requestId"], "resident", "issued-gate")
        claim, session = confirm_invite(self.path, invite)
        renamed = "Jalan Bandar Baharu"
        new_street = {"name": renamed, "aliases": [self.entry["street"]]}
        row = {**snapshot["addresses"][0], "street": renamed}
        new_snapshot = {**snapshot, "streets": [new_street], "addresses": [row]}
        ambiguous = {**new_snapshot, "streets": [new_street, {"name": "Jalan Lain", "aliases": new_street["aliases"]}]}
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            import_registry(ambiguous, self.path)
        with self.assertRaisesRegex(ValueError, "issued addressId"):
            import_registry({**new_snapshot, "addresses": [{**row, "addressId": "replacement"}]}, self.path)
        self.assertEqual(saved_address(self.path, session)["alamatCode"], claim["alamatCode"])

        import_registry(new_snapshot, self.path)
        self.assertEqual(saved_address(self.path, session)["address"]["street"], renamed)
        with_conflict = [row, {**row, "addressId": "another-candidate", "verification": None}]
        import_registry({**new_snapshot, "addresses": with_conflict}, self.path)
        self.assertEqual(resolve_address(self.address, self.path)["reason"], "conflicting_records")
        import_registry(new_snapshot, self.path)
        newest = "Jalan Bandar Timur"
        next_snapshot = {**new_snapshot, "streets": [{"name": newest, "aliases": [renamed]}],
                         "addresses": [{**row, "street": newest}]}
        import_registry(next_snapshot, self.path)
        self.assertEqual(saved_address(self.path, session)["address"]["street"], newest)
        import_registry(new_snapshot, self.path)
        import_registry(snapshot, self.path)
        self.assertEqual(resolve_address(self.address, self.path)["addressId"], "issued-gate")
        import_registry({**new_snapshot, "addresses": []}, self.path)
        self.assertEqual(saved_address(self.path, session), {"status": "none"})
        withdrawn = self.path.with_name("withdrawn-street.sqlite3")
        with closing(sqlite3.connect(self.path)) as source, closing(sqlite3.connect(withdrawn)) as copy:
            source.backup(copy)
        other_street = {**new_snapshot, "streets": [{"name": "Jalan Desa Temiang 1"}], "addresses": []}
        import_registry(other_street, withdrawn)
        split = [{"name": "Jalan Timur", "aliases": [renamed]}, {"name": "Jalan Barat", "aliases": [self.entry["street"]]}]
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            import_registry({**other_street, "streets": split}, withdrawn)
        self.assertEqual(save_map_entrance(self.entry, withdrawn)["addressId"], "issued-gate")
        self.assertEqual(saved_address(withdrawn, session)["alamatCode"], claim["alamatCode"])

        # Earlier registries kept the issue-time spelling even after the street was renamed.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE alamat_codes SET street = ? WHERE address_id = ?", (self.entry["street"], "issued-gate"))
            db.execute("DROP TABLE alamat_code_street_history")
        with self.assertRaisesRegex(ValueError, "issued addressId"):
            import_registry({**new_snapshot, "addresses": [{**row, "addressId": "replacement"}]}, self.path)
        self.assertEqual(save_map_entrance(self.entry, self.path)["addressId"], "issued-gate")
        self.assertEqual(saved_address(self.path, session)["alamatCode"], claim["alamatCode"])
        resolved = resolve_address(self.address, self.path)
        self.assertEqual((resolved["address"]["street"], resolved["alamatCode"]), (renamed, claim["alamatCode"]))

    def test_list_renders_saved_buildings_and_legacy_entrances_without_creating_a_registry(self):
        self.assertEqual(list_map_addresses({}, self.path), {"records": []})
        self.assertFalse(self.path.exists())
        lng, lat = self.entry["entrance"].values()
        ring = [[lng - .00003, lat + .00002], [lng + .00003, lat + .00002],
                [lng + .00003, lat + .0001], [lng - .00003, lat + .0001], [lng - .00003, lat + .00002]]
        footprint = {"type": "Polygon", "coordinates": [ring]}
        saved = save_map_entrance({**self.entry, "footprint": footprint}, self.path)
        save_map_entrance({**self.entry, "houseNumber": "990", "entrance": {"lng": lng + .00004, "lat": lat}}, self.path)
        records = list_map_addresses({}, self.path)["records"]
        self.assertEqual([row["houseNumber"] for row in records], ["989", "990"])
        self.assertEqual((records[0]["id"], records[0]["footprint"]), (saved["addressId"], footprint))
        self.assertNotIn("footprint", records[1])
        save_map_entrance({**self.entry, "addressId": saved["addressId"], "entrance": {"lng": lng - .00004, "lat": lat}}, self.path)
        self.assertNotIn("footprint", list_map_addresses({}, self.path)["records"][0])

    def test_saved_map_includes_reviewed_plates_once_without_inventing_entrances(self):
        camera = {"lat": 2.7609508, "lng": 101.9344917}
        photo = {**camera, "number": 1, "heading": 180, "fov": 48}
        street = self.entry["street"]
        register_batch(self.path, "first-review", street, [
            {**photo, "ocr": "15"}, {**photo, "number": 2, "ocr": "989"},
            {**photo, "number": 3, "ocr": "21"}, {**photo, "number": 4, "ocr": "60"},
        ])
        updated_camera = {**camera, "lng": camera["lng"] + .00005}
        register_batch(self.path, "later-review", street, [{**photo, **updated_camera, "ocr": "15/J3"}])
        register_batch(self.path, "missing-review", street, [{**photo, "ocr": "15"}])
        register_batch(self.path, "other-street", "Jalan Desa Temiang 2", [
            {**photo, "lat": 2.760488, "lng": 101.9343666, "ocr": "989"},
        ])
        self.enterContext(patch("street_review.media_folder", side_effect=lambda batch: self.path.parent / batch))
        for batch, frame in (("later-review", 1), ("first-review", 2)):
            photo_dir = self.path.parent / batch
            photo_dir.mkdir()
            with Image.new("RGB", (32, 32), "blue") as image:
                image.save(photo_dir / f"{frame}.jpg")

        def feedback(batch, frame, action="correct", revision=None):
            return save_feedback(self.path, {"batch": batch, "frame": frame, "action": action, "revision": revision,
                                             "literal": None, "note": ""})

        for batch, frame in (("first-review", 1), ("first-review", 2), ("later-review", 1), ("missing-review", 1),
                             ("other-street", 1)):
            self.assertEqual(feedback(batch, frame)["status"], "saved")
        rejected = feedback("first-review", 3)
        self.assertEqual(feedback("first-review", 3, "unreadable", rejected["revision"])["status"], "saved")

        self.assertEqual(list_map_addresses({}, self.path), {"records": []})
        initial = list_map_addresses({"includeReviewed": True}, self.path)
        self.assertEqual(initial["records"], [])
        self.assertEqual([(r["street"], r["houseNumber"], r["plateText"]) for r in initial["reviewedPlates"]], [
            ("Jalan Desa Temiang 2", "989", "989"), (street, "15", "15/J3"), (street, "989", "989"),
        ])
        self.assertTrue(all("entrance" not in row and "footprint" not in row for row in initial["reviewedPlates"]))
        self.assertEqual(initial["reviewedPlates"][1]["capturePoint"], updated_camera)
        self.assertEqual(initial["reviewedPlates"][1]["photoUrl"], "/alamat/street-review/later-review/photo/1")
        self.assertNotIn("photoUrl", initial["reviewedPlates"][0])

        saved = save_map_entrance(self.entry, self.path)
        after = list_map_addresses({"includeReviewed": True}, self.path)
        record, = after["records"]
        self.assertEqual(record["id"], saved["addressId"])
        self.assertEqual(record["entrance"], self.entry["entrance"])
        self.assertEqual(record["plateReview"], {"plateText": "989", "photoUrl": "/alamat/street-review/first-review/photo/2"})
        self.assertNotIn("capturePoint", record)
        self.assertEqual([(r["street"], r["houseNumber"]) for r in after["reviewedPlates"]],
                         [("Jalan Desa Temiang 2", "989"), (street, "15")])

    def test_ambiguous_alias_cannot_attach_review_to_either_registered_door(self):
        alias = "Jalan Desa Temiang 2"
        unsurveyed_alias = "Lorong Lama"
        streets = ["Lorong Barat", "Lorong Timur"]
        import_registry({
            "coverage": {"locality": "Taman Desa Temiang", "postcode": "70200"},
            "streets": [{"name": street, "aliases": [alias, unsurveyed_alias]} for street in streets],
            "addresses": [{"addressId": f"door-{index}", "street": street, "houseNumber": "42",
                           "verification": {"entrance": self.entry["entrance"], "approachStreet": street,
                                            "evidence": {"source": "field_check", "checkedAt": "2026-01-02T03:04:05Z"}}}
                          for index, street in enumerate(streets)],
        }, self.path)
        self.enterContext(patch("street_review.media_folder", side_effect=lambda batch: self.path.parent / batch))
        for batch, name in (("shared-alias", alias), ("shared-unsurveyed-alias", unsurveyed_alias)):
            self.assertEqual(resolve_address({"address": f"42 {name}, 70200"}, self.path)["reason"], "ambiguous_street")
            register_batch(self.path, batch, name, [
                {"number": 1, "lat": 2.760488, "lng": 101.9343666, "heading": 180, "fov": 48, "ocr": "42"},
            ])
            self.assertEqual(save_feedback(self.path, {"batch": batch, "frame": 1, "action": "correct",
                                                      "revision": None, "literal": None, "note": ""})["status"], "saved")
            folder = self.path.parent / batch
            folder.mkdir()
            with Image.new("RGB", (32, 32), "blue") as photo:
                photo.save(folder / "1.jpg")
        result = list_map_addresses({"includeReviewed": True}, self.path)
        self.assertEqual([record["street"] for record in result["records"]], streets)
        self.assertTrue(all("plateReview" not in record for record in result["records"]))
        self.assertEqual([(record["street"], record["photoUrl"]) for record in result["reviewedPlates"]], [
            (alias, "/alamat/street-review/shared-alias/photo/1"),
            (unsurveyed_alias, "/alamat/street-review/shared-unsurveyed-alias/photo/1"),
        ])
        self.assertTrue(all("capturePoint" not in record for record in result["reviewedPlates"]))

    def test_unrelated_camera_points_keep_plate_evidence_out_of_map_bounds(self):
        street = "Jalan Desa Temiang 2"
        batch = "missing-gps"
        register_batch(self.path, batch, street, [
            {"number": 1, "lat": 0, "lng": 0, "heading": 180, "fov": 48, "ocr": "42"},
            {"number": 2, "lat": 2.7609508, "lng": 101.9344917, "heading": 180, "fov": 48, "ocr": "44"},
        ])
        for frame in (1, 2):
            self.assertEqual(save_feedback(self.path, {"batch": batch, "frame": frame, "action": "correct",
                                                      "revision": None, "literal": None, "note": ""})["status"], "saved")
        # The map must also be able to read a legacy database before the next review write.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("ALTER TABLE street_review_frames DROP COLUMN pitch")
        folder = self.path.parent / batch
        folder.mkdir()
        with Image.new("RGB", (32, 32), "blue") as photo:
            photo.save(folder / "1.jpg")
        with patch("street_review.media_folder", return_value=folder):
            plates = list_map_addresses({"includeReviewed": True}, self.path)["reviewedPlates"]
        self.assertEqual([record["houseNumber"] for record in plates], ["42", "44"])
        self.assertEqual(plates[0]["photoUrl"], f"/alamat/street-review/{batch}/photo/1")
        self.assertTrue(all("capturePoint" not in record and "frontageEstimate" not in record for record in plates))

    def test_review_under_registered_name_and_survey_alias_shares_one_address(self):
        surveyed = "Jalan Desa Temiang 2"
        canonical = "Lorong Timur"
        camera = {"lat": 2.760488, "lng": 101.9343666}
        snapshot = {"coverage": {"locality": "Taman Desa Temiang", "postcode": "70200"},
                    "streets": [{"name": canonical, "aliases": [surveyed]}], "addresses": []}
        import_registry(snapshot, self.path)
        with patch("street_review.media_folder", side_effect=lambda batch: self.path.parent / batch):
            for batch, street in (("survey-name", surveyed), ("registered-name", canonical)):
                register_batch(self.path, batch, street, [
                    {**camera, "number": 1, "heading": 180, "pitch": 0, "fov": 48, "ocr": "42"},
                ])
                folder = self.path.parent / batch
                folder.mkdir()
                with Image.new("RGB", (32, 32), "blue") as photo:
                    photo.save(folder / "1.jpg")
                self.assertEqual(save_feedback(self.path, {"batch": batch, "frame": 1, "action": "correct",
                                                          "revision": None, "literal": None, "note": ""})["status"], "saved")
            record, = list_map_addresses({"includeReviewed": True}, self.path)["reviewedPlates"]
            self.assertEqual((record["street"], record["capturePoint"]), (canonical, camera))
            self.assertEqual(record["photoUrl"], "/alamat/street-review/registered-name/photo/1")

            snapshot["addresses"] = [{"addressId": "field-checked", "street": canonical, "houseNumber": "42",
                                      "verification": {"entrance": camera, "approachStreet": surveyed,
                                                       "evidence": {"source": "field_check", "checkedAt": "2026-01-02T03:04:05Z"}}}]
            import_registry(snapshot, self.path)
            result = list_map_addresses({"includeReviewed": True}, self.path)
        self.assertEqual(result["reviewedPlates"], [])
        self.assertEqual(result["records"][0]["plateReview"]["photoUrl"], record["photoUrl"])

    def test_shared_roof_leaves_two_selectable_entrances(self):
        lng, lat = self.entry["entrance"].values()
        ring = [[lng - .00003, lat + .00002], [lng + .00006, lat + .00002],
                [lng + .00006, lat + .0001], [lng - .00003, lat + .0001], [lng - .00003, lat + .00002]]
        first = {"type": "Polygon", "coordinates": [ring]}
        subdivided = [ring[0], [lng, ring[0][1]], *ring[1:]]
        reverse = {"type": "Polygon", "coordinates": [subdivided[::-1]]}
        save_map_entrance({**self.entry, "footprint": first}, self.path)
        second = save_map_entrance({**self.entry, "houseNumber": "990", "entrance": {"lng": lng + .00004, "lat": lat},
                                    "footprint": reverse}, self.path)
        records = list_map_addresses({}, self.path)["records"]
        self.assertEqual([row["houseNumber"] for row in records], ["989", "990"])
        self.assertTrue(all("footprint" not in row for row in records))
        self.assertNotIn("footprint", second)

    def test_correcting_a_gate_keeps_the_measured_roof_and_new_reviewed_camera(self):
        lng, lat = self.entry["entrance"].values()
        footprint = {"type": "Polygon", "coordinates": [[
            [lng - .00003, lat - .00004], [lng + .00003, lat - .00004], [lng + .00003, lat + .00002],
            [lng - .00003, lat + .00002], [lng - .00003, lat - .00004],
        ]]}
        camera = {"pano": "checked-camera", "point": {"lng": lng + .0001, "lat": lat + .00004},
                  "heading": 224, "pitch": -8, "zoom": 1.5}
        saved = save_map_entrance({**self.entry, "footprint": footprint, "viewpoint": camera}, self.path)
        corrected_gate = {"lng": round(lng + .000015, 6), "lat": lat}
        corrected_camera = {**camera, "heading": 214}
        corrected = save_map_entrance({**self.entry, "addressId": saved["addressId"], "entrance": corrected_gate,
                                       "viewpoint": corrected_camera}, self.path)
        durable = {key: value for key, value in corrected_camera.items() if key != "pano"}
        self.assertEqual((corrected["entrance"], corrected["footprint"], corrected["viewpoint"]),
                         (corrected_gate, footprint, durable))
        record, = list_map_addresses({}, self.path)["records"]
        self.assertEqual((record["entrance"], record["footprint"]), (corrected_gate, footprint))
        self.assertEqual(record["viewpoint"], durable)
        self.assertEqual(saved_map_entrance({"addressId": saved["addressId"]}, self.path)["viewpoint"], durable)
        result = search_address_photos({"street": self.entry["street"], "houseNumber": "989", "postcode": "70200"})
        self.assertEqual((result["entrance"], result["viewpoint"]), (corrected_gate, durable))
        with self.assertRaises(ValueError):
            save_map_entrance({**self.entry, "viewpoint": {**camera, "heading": 361}}, self.path)
        self.assertEqual(saved_map_entrance({"addressId": saved["addressId"]}, self.path)["viewpoint"], durable)

        precise_gate = {**corrected_gate, "lng": corrected_gate["lng"] + .0000004}
        snapshot = {
            "coverage": {"locality": "Taman Desa Temiang", "postcode": "70200"},
            "streets": [{"name": self.entry["street"]}],
            "addresses": [{"addressId": saved["addressId"], "street": self.entry["street"], "houseNumber": "989",
                           "verification": {"entrance": precise_gate, "approachStreet": self.entry["street"],
                                            "evidence": {"source": "field_check", "checkedAt": "2036-01-02T03:04:05Z"}}}],
        }
        import_registry(snapshot, self.path)
        record, = list_map_addresses({}, self.path)["records"]
        self.assertEqual((record["entrance"], record["footprint"], record["viewpoint"]), (precise_gate, footprint, durable))

        snapshot["addresses"][0]["verification"]["entrance"] = {**precise_gate, "lng": lng - .00004}
        import_registry(snapshot, self.path)
        record, = list_map_addresses({}, self.path)["records"]
        self.assertNotIn("viewpoint", record)


if __name__ == "__main__":
    unittest.main()
