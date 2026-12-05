import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from PIL import Image
from shapely.geometry import Point

from address_photo_evidence import photo_key, read_and_store_plate, uploaded_plate
from alamat_codes import registry
from facade_transcription import blind_transcribe
from import_addresses import import_registry
from investigation import address_photo_scope, investigate, store_photo_view
from map_address_photos import search_address_photos
from map_address_registry import list_map_addresses, save_map_entrance, saved_map_entrance

ADDRESS = "18 Jalan Desa Temiang 1, 70200"
STREET = "Jalan Desa Temiang 1"


class AddressPhotoEvidenceTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.registry = Path(directory) / "registry.sqlite3"
        self.enterContext(patch.dict("os.environ", {"ALAMAT_ADDRESS_DB": str(self.registry)}))
        self.scope = address_photo_scope(ADDRESS, STREET, None)
        self.photo = Image.new("RGB", (640, 480), "#7b756b")

    def mark(self, literal, agrees=True):
        return {"text": literal, "agrees": agrees, "surface": "pillar",
                "box": (25, 110, 120, 150), "crop": self.photo}

    def test_search_returns_photo_even_without_along_street_coverage(self):
        with patch("address_photo_evidence.blind_transcribe", return_value=self.mark("18-J1")) as read:
            saved = read_and_store_plate(self.registry, self.photo, "test", self.scope)
        read.assert_called_once_with(self.photo, "test")
        self.assertEqual(saved["status"], "saved")
        with patch("investigation.scan_nearby", return_value={"status": "no_coverage", "scanned": 0}):
            result = investigate(STREET, "70200", self.scope["locality"], "18", None, None,
                                 {"cancelled": Event(), "useAgent": False})
        self.assertEqual((result["status"], result["plate"]["literal"]), ("needs_evidence", "18-J1"))
        self.assertNotIn("entrance", result)
        self.assertEqual(result["entrances"], [])
        self.assertEqual(list_map_addresses({}, self.registry)["records"], [])

    def test_wrong_street_or_number_cannot_overwrite_the_photo(self):
        with patch("address_photo_evidence.blind_transcribe", return_value=self.mark("18-J1")):
            read_and_store_plate(self.registry, self.photo, "test", self.scope)
        for literal in ("18-J2", "16-J1"):
            with self.subTest(literal=literal), patch("address_photo_evidence.blind_transcribe", return_value=self.mark(literal)):
                different_photo = Image.new("RGB", self.photo.size, "white")
                result = read_and_store_plate(self.registry, different_photo, "test", self.scope)
                self.assertEqual(result, {"status": "different_plate", "literal": literal})
        self.assertEqual(uploaded_plate(self.registry, "70200", self.scope["locality"], STREET, "18")["literal"], "18-J1")
        self.assertIsNone(uploaded_plate(self.registry, "70201", self.scope["locality"], STREET, "18"))
        with self.assertRaises(ValueError):
            address_photo_scope(ADDRESS, "Jalan Desa Temiang 2", None)

    def test_disagreeing_reads_do_not_enter_the_registry(self):
        with patch("address_photo_evidence.blind_transcribe", return_value=self.mark("18-J1", agrees=False)):
            result = read_and_store_plate(self.registry, self.photo, "test", self.scope)
        self.assertEqual(result["status"], "unreadable")
        self.assertFalse(self.registry.exists())

    def test_first_upload_initializes_a_precreated_empty_registry(self):
        self.registry.touch()
        with patch("address_photo_evidence.blind_transcribe", return_value=self.mark("18-J1")) as read:
            result = read_and_store_plate(self.registry, self.photo, "test", self.scope)
        read.assert_called_once()
        self.assertEqual(result["status"], "saved")
        self.assertEqual(uploaded_plate(self.registry, "70200", self.scope["locality"], STREET, "18"), result["plate"])

    def test_an_archived_upload_cannot_be_restored_through_a_registered_alias(self):
        alternate = "Jalan Temiang Satu"
        entrance = {"lng": 101.9353, "lat": 2.7598}
        import_registry({
            "coverage": {"locality": "Desa Temiang", "aliases": [self.scope["locality"]], "postcode": "70200"},
            "streets": [{"name": alternate, "aliases": [STREET]}],
            "addresses": [{"addressId": "checked-gate", "street": alternate, "houseNumber": "18",
                           "verification": {"entrance": entrance, "approachStreet": STREET,
                                            "evidence": {"source": "field_check", "checkedAt": "2026-01-01T00:00:00Z"}}}],
        }, self.registry)
        seed = {"country": "MY", "street": alternate, "locality": "Desa Temiang",
                "houseNumber": "18", "postcode": "70200", "point": entrance}
        using_alias = address_photo_scope(f"18 {alternate}, Desa Temiang, 70200 Seremban", alternate, seed)
        with patch("address_photo_evidence.blind_transcribe", return_value=self.mark("18")) as read:
            self.assertEqual(read_and_store_plate(self.registry, self.photo, "test", using_alias)["status"], "saved")
            moved = {"entrance": {**entrance, "lng": 101.93534}, "addressId": "checked-gate",
                     "street": STREET, "houseNumber": "18"}
            save_map_entrance(moved, self.registry)
            self.assertEqual(read_and_store_plate(self.registry, self.photo, "test", self.scope), {"status": "archived"})
            read.assert_called_once()
            save_map_entrance(moved, self.registry)
            self.assertIsNone(saved_map_entrance({"addressId": "checked-gate"}, self.registry)["facade"])

    def test_a_move_during_ocr_does_not_attach_a_photo_to_the_corrected_gate(self):
        entry = {"street": STREET, "houseNumber": "18", "entrance": {"lng": 101.9353, "lat": 2.7598}}
        saved = save_map_entrance(entry, self.registry)
        with patch("address_photo_evidence.blind_transcribe", return_value=self.mark("18-J1")):
            read_and_store_plate(self.registry, self.photo, "test", self.scope)
        moved = {**entry, "entrance": {**entry["entrance"], "lng": 101.93534}, "addressId": saved["addressId"]}

        def read_during_move(*_):
            save_map_entrance(moved, self.registry)
            return {**self.mark("18-J1"), "appearance": {"recognitionHint": "Old blue gate."}}

        with patch("address_photo_evidence.blind_transcribe", side_effect=read_during_move):
            second = Image.new("RGB", self.photo.size, "white")
            self.assertEqual(read_and_store_plate(self.registry, second, "test", self.scope), {"status": "gate_changed"})
        save_map_entrance(moved, self.registry)
        self.assertIsNone(saved_map_entrance({"addressId": saved["addressId"]}, self.registry)["facade"])

    def test_archived_upload_stays_with_its_address_id_after_its_alias_is_removed(self):
        alias = "Jalan Temiang Satu"
        original = {"lng": 101.9353, "lat": 2.7598}
        verification = {"entrance": original, "approachStreet": STREET,
                        "evidence": {"source": "field_check", "checkedAt": "2026-01-01T00:00:00Z"}}
        address = {"addressId": "checked-gate", "street": STREET, "houseNumber": "18", "verification": verification}
        snapshot = {"coverage": {"locality": self.scope["locality"], "postcode": "70200"},
                    "streets": [{"name": STREET, "aliases": [alias]}], "addresses": [address]}
        import_registry(snapshot, self.registry)
        with patch("address_photo_evidence.blind_transcribe", return_value=self.mark("18")) as read:
            result = read_and_store_plate(self.registry, self.photo, "test", {**self.scope, "street": alias})
            self.assertEqual(result["status"], "saved")
            with closing(sqlite3.connect(self.registry)) as db, db:
                db.execute("UPDATE uploaded_address_photos SET plate=json_remove(plate, '$.addressId')")
            without_alias = {**snapshot, "streets": [{"name": STREET}]}
            import_registry(without_alias, self.registry)
            moved = {**original, "lng": 101.93534}
            import_registry({**without_alias, "addresses": [{
                **address, "verification": {**verification, "entrance": moved},
            }]}, self.registry)
            self.assertEqual(read_and_store_plate(self.registry, self.photo, "test", self.scope), {"status": "archived"})
            read.assert_called_once()

    def test_moving_a_gate_does_not_archive_another_streets_shared_alias(self):
        other_street = "Jalan Desa Temiang 2"
        original = {"lng": 101.9353, "lat": 2.7598}
        addresses = [
            {"addressId": address_id, "street": street, "houseNumber": "18", "verification": {
                "entrance": entrance, "approachStreet": street,
                "evidence": {"source": "field_check", "checkedAt": "2026-01-01T00:00:00Z"},
            }}
            for address_id, street, entrance in (("moved-gate", STREET, original),
                ("unchanged-gate", other_street, {**original, "lat": 2.7601}))
        ]
        snapshot = {"coverage": {"locality": self.scope["locality"], "postcode": "70200"},
                    "streets": [{"name": STREET}, {"name": other_street}], "addresses": addresses}
        import_registry(snapshot, self.registry)
        with patch("address_photo_evidence.blind_transcribe", return_value=self.mark("18-J2")):
            result = read_and_store_plate(self.registry, self.photo, "test", {**self.scope, "street": other_street})
            self.assertEqual(result["status"], "saved")
        import_registry({**snapshot, "streets": [{"name": STREET, "aliases": [other_street]}, {"name": other_street}]},
                        self.registry)
        save_map_entrance({"street": STREET, "houseNumber": "18", "addressId": "moved-gate",
                           "entrance": {**original, "lng": 101.93534}}, self.registry)
        self.assertEqual(saved_map_entrance({"addressId": "unchanged-gate"}, self.registry)["facade"], result["plate"])
        # Retain coverage for legacy photos written before upload ownership was stored.
        with closing(sqlite3.connect(self.registry)) as db, db:
            db.execute("UPDATE uploaded_address_photos SET plate=json_remove(plate, '$.addressId')")
        corrected = {**addresses[1]["verification"], "entrance": {"lng": 101.93534, "lat": 2.7601}}
        import_registry({**snapshot, "addresses": [addresses[0], {**addresses[1], "verification": corrected}]}, self.registry)
        self.assertIsNone(saved_map_entrance({"addressId": "unchanged-gate"}, self.registry)["facade"])
        with patch("address_photo_evidence.blind_transcribe") as read:
            self.assertEqual(read_and_store_plate(self.registry, self.photo, "", {**self.scope, "street": other_street}),
                             {"status": "archived"})
        read.assert_not_called()

    def test_operator_street_view_review_preserves_a_readable_plate_without_claiming_a_door(self):
        camera = {"pano": "test-camera", "point": {"lng": 101.93516, "lat": 2.75975},
                  "heading": 190, "pitch": -2, "zoom": 1}
        saved = {"literal": "18-J1", "viewpoint": camera, "description": "To the left of the shutters.",
                 "checkedAt": "2026-11-28T00:00:00+00:00"}
        with registry(self.registry, write=True) as db:
            db.execute("CREATE TABLE reviewed_street_views (postcode TEXT, locality TEXT, street TEXT, number TEXT, review TEXT)")
            db.execute("INSERT INTO reviewed_street_views VALUES (?, ?, ?, ?, ?)",
                       (*photo_key("70200", self.scope["locality"], STREET, "18"), json.dumps(saved)))
        with patch("investigation.scan_nearby") as scan:
            result = investigate(STREET, "70200", self.scope["locality"], "18", None, None,
                                 {"cancelled": Event(), "useAgent": False})
        scan.assert_not_called()
        self.assertEqual(result["streetReview"], saved)
        self.assertEqual(result["status"], "needs_evidence")
        self.assertNotIn("entrance", result)
        self.assertEqual(list_map_addresses({}, self.registry)["records"], [])

    def test_saved_camera_stays_with_photo_and_does_not_verify_the_entrance(self):
        with patch("address_photo_evidence.blind_transcribe", return_value=self.mark("18-J1")):
            plate = read_and_store_plate(self.registry, self.photo, "test", self.scope)["plate"]
        camera = {"pano": "test-camera", "point": {"lng": 101.93516, "lat": 2.75975},
                  "heading": 190, "pitch": -2, "zoom": 1}
        payload = {"address": ADDRESS, "street": STREET, "literal": "18-J1", "viewpoint": camera, "photoId": plate["photoId"]}
        self.assertEqual(store_photo_view({**payload, "literal": "16-J1"})["status"], "photo_changed")
        far = {**camera, "point": {"lng": 101.91, "lat": 2.76}}
        self.assertEqual(store_photo_view({**payload, "viewpoint": far})["status"], "outside_street")
        self.assertEqual(store_photo_view(payload), {"status": "saved", "viewpoint": camera})
        area = Point(camera["point"]["lng"], camera["point"]["lat"] - .00010).buffer(.00006)
        with patch("investigation.scan_nearby", return_value={"status": "no_coverage", "scanned": 0}):
            job = {"cancelled": Event(), "useAgent": False}
            result = investigate(STREET, "70200", self.scope["locality"], "18", None, None, job)
            selected = investigate(STREET, "70200", self.scope["locality"], None, area, camera["point"], job)
        self.assertEqual(result["plate"]["viewpoint"], camera)
        self.assertEqual(result["status"], "needs_evidence")
        self.assertNotIn("entrance", result)
        self.assertEqual(selected["streetReviews"]["entries"], [{"number": "18", "plate": result["plate"]}])
        self.assertEqual(selected["entrances"], [])

    def test_repeat_upload_skips_vision_and_replacement_archives_previous_evidence(self):
        appearance = {"doorStyle": "Grey roller shutters", "recognitionHint": "Look left of the grey shutters."}
        mark = {**self.mark("18-J1"), "appearance": appearance}
        with patch("address_photo_evidence.blind_transcribe", return_value=mark) as read:
            first = read_and_store_plate(self.registry, self.photo, "test", self.scope)["plate"]
            self.assertEqual(first["appearance"], appearance)
            self.assertEqual(read_and_store_plate(self.registry, self.photo, "", self.scope)["plate"], first)
            second = read_and_store_plate(self.registry, Image.new("RGB", self.photo.size, "white"), "test", self.scope)["plate"]
            self.assertNotEqual(second["photoId"], first["photoId"])
            self.assertEqual(read_and_store_plate(self.registry, self.photo, "", self.scope)["plate"], second)
            self.assertEqual(read.call_count, 2)
        with closing(sqlite3.connect(self.registry)) as db:
            self.assertEqual(db.execute("SELECT photo_id FROM address_photo_history").fetchall(), [(first["photoId"],)])

    def test_saved_map_restores_a_photo_viewpoint_and_prefers_a_verified_camera(self):
        gate = {"street": STREET, "houseNumber": "18", "entrance": {"lng": 101.9353, "lat": 2.7598}}
        saved = save_map_entrance(gate, self.registry)
        with patch("address_photo_evidence.blind_transcribe", return_value=self.mark("18-J1")):
            plate = read_and_store_plate(self.registry, self.photo, "test", self.scope)["plate"]
        camera = {"pano": "test-camera", "point": {"lng": 101.93516, "lat": 2.75975}, "heading": 190, "pitch": -2, "zoom": 1}
        payload = {"address": ADDRESS, "street": STREET, "literal": "18-J1", "viewpoint": camera, "photoId": plate["photoId"]}
        self.assertEqual(store_photo_view(payload)["status"], "saved")

        record, = list_map_addresses({}, self.registry)["records"]
        detail = saved_map_entrance({"addressId": saved["addressId"]}, self.registry)
        self.assertEqual(record["viewpoint"], detail["facade"]["viewpoint"])
        self.assertEqual(record["viewpoint"], camera)
        self.assertNotIn("facade", record)

        save_map_entrance(gate, self.registry)
        # Older databases could attach a photo before the photo's viewpoint was stored.
        with registry(self.registry, write=True) as db:
            db.execute("UPDATE addresses SET verification=json_remove(verification, '$.facade.viewpoint') WHERE id=?",
                       (saved["addressId"],))
        record, = list_map_addresses({}, self.registry)["records"]
        self.assertEqual(record["viewpoint"], camera)
        self.assertEqual(saved_map_entrance({"addressId": saved["addressId"]}, self.registry)["viewpoint"], camera)
        query = {"street": STREET, "houseNumber": "18", "postcode": "70200"}
        self.assertEqual(search_address_photos(query)["viewpoint"], camera)
        area = Point(gate["entrance"]["lng"], gate["entrance"]["lat"]).buffer(.00006)
        with patch("investigation.scan_nearby", return_value={"status": "no_coverage", "scanned": 0}):
            selection = investigate(STREET, "70200", self.scope["locality"], None, area, camera["point"],
                                    {"cancelled": Event(), "useAgent": False})
        self.assertEqual(selection["entrances"][0]["viewpoint"], camera)

        aligned = {**camera, "heading": 196}
        self.assertEqual(store_photo_view({**payload, "viewpoint": aligned})["status"], "saved")
        with patch("address_photo_evidence.blind_transcribe", return_value=self.mark("18-J1")):
            replacement = read_and_store_plate(self.registry, Image.new("RGB", self.photo.size, "white"), "test", self.scope)["plate"]
        self.assertEqual(store_photo_view({**payload, "photoId": replacement["photoId"], "viewpoint": camera})["status"], "saved")
        record, = list_map_addresses({}, self.registry)["records"]
        self.assertEqual(record["viewpoint"], aligned)
        self.assertEqual(saved_map_entrance({"addressId": saved["addressId"]}, self.registry)["facade"]["viewpoint"], aligned)

        save_map_entrance({**gate, "viewpoint": {**camera, "heading": 203}}, self.registry)
        record, = list_map_addresses({}, self.registry)["records"]
        self.assertEqual(record["viewpoint"]["heading"], 203)
        self.assertNotIn("pano", record["viewpoint"])

    def test_aliased_camera_and_owned_history_reopen_the_linked_facade(self):
        alternate = "Jalan Temiang Satu"
        entrance = {"lng": 101.9353, "lat": 2.7598}
        address_id = "checked-gate"
        snapshot = {
            "coverage": {"locality": "Desa Temiang", "aliases": [self.scope["locality"]], "postcode": "70200"},
            "streets": [{"name": alternate, "aliases": [STREET]}],
            "addresses": [{"addressId": address_id, "street": alternate, "houseNumber": "18",
                           "verification": {"entrance": entrance, "approachStreet": STREET,
                                            "evidence": {"source": "field_check", "checkedAt": "2026-01-01T00:00:00Z"}}}],
        }
        without_alias = {**snapshot, "streets": [{"name": alternate}]}
        import_registry(snapshot, self.registry)
        camera = {"pano": "test-camera", "point": {"lng": 101.93516, "lat": 2.75975}, "heading": 190, "pitch": -2, "zoom": 1}
        with patch("address_photo_evidence.blind_transcribe", return_value=self.mark("18-J1")):
            plate = read_and_store_plate(self.registry, self.photo, "test", self.scope)["plate"]
        self.assertEqual(plate["addressId"], address_id)
        payload = {"address": ADDRESS, "street": STREET, "literal": "18-J1", "viewpoint": camera, "photoId": plate["photoId"]}
        self.assertEqual(store_photo_view(payload)["status"], "saved")
        self.assertEqual(list_map_addresses({}, self.registry)["records"][0]["viewpoint"], camera)
        import_registry(without_alias, self.registry)
        self.assertEqual(list_map_addresses({}, self.registry)["records"][0]["viewpoint"], camera)
        import_registry(snapshot, self.registry)

        save_map_entrance({"street": STREET, "houseNumber": "18", "entrance": entrance}, self.registry)
        with registry(self.registry, write=True) as db:
            db.execute("UPDATE addresses SET verification=json_remove(verification, '$.facade.viewpoint') WHERE id=?",
                       (address_id,))
        with patch("address_photo_evidence.blind_transcribe", return_value=self.mark("18-J1")):
            replacement = read_and_store_plate(self.registry, Image.new("RGB", self.photo.size, "white"), "test", self.scope)["plate"]
        self.assertEqual(store_photo_view({**payload, "photoId": replacement["photoId"],
                                           "viewpoint": {**camera, "heading": 220}})["status"], "saved")
        record, = list_map_addresses({}, self.registry)["records"]
        self.assertEqual(record["viewpoint"], camera)
        self.assertEqual(saved_map_entrance({"addressId": address_id}, self.registry)["viewpoint"], camera)
        query = {"street": STREET, "houseNumber": "18", "postcode": "70200"}
        self.assertEqual(search_address_photos(query)["viewpoint"], camera)
        area = Point(entrance["lng"], entrance["lat"]).buffer(.00006)
        with patch("investigation.scan_nearby", return_value={"status": "no_coverage", "scanned": 0}):
            selection = investigate(STREET, "70200", self.scope["locality"], None, area, camera["point"],
                                    {"cancelled": Event(), "useAgent": False})
        self.assertEqual(selection["entrances"][0]["viewpoint"], camera)

        import_registry(without_alias, self.registry)
        self.assertEqual(list_map_addresses({}, self.registry)["records"][0]["viewpoint"], camera)
        with registry(self.registry, write=True) as db:
            db.execute("UPDATE address_photo_history SET plate=json_set(plate, '$.addressId', 'another-address')")
        self.assertNotIn("viewpoint", list_map_addresses({}, self.registry)["records"][0])

    def test_camera_and_facade_stay_paired_across_approved_upload_aliases(self):
        alternate = "Jalan Temiang Satu"
        entrance = {"lng": 101.9353, "lat": 2.7598}
        address_id = "checked-gate"
        import_registry({
            "coverage": {"locality": "Desa Temiang", "aliases": [self.scope["locality"]], "postcode": "70200"},
            "streets": [{"name": alternate, "aliases": [STREET]}],
            "addresses": [{"addressId": address_id, "street": alternate, "houseNumber": "18",
                           "verification": {"entrance": entrance, "approachStreet": STREET,
                                            "evidence": {"source": "field_check", "checkedAt": "2026-01-01T00:00:00Z"}}}],
        }, self.registry)
        canonical_address = f"18 {alternate}, Desa Temiang, 70200 Seremban"
        seed = {"country": "MY", "street": alternate, "locality": "Desa Temiang",
                "houseNumber": "18", "postcode": "70200", "point": entrance}
        canonical_scope = address_photo_scope(canonical_address, alternate, seed)
        with patch("address_photo_evidence.blind_transcribe", return_value=self.mark("18")):
            canonical_plate = read_and_store_plate(self.registry, self.photo, "test", canonical_scope)["plate"]
        surveyed_photo = Image.new("RGB", self.photo.size, "white")
        with patch("address_photo_evidence.blind_transcribe", return_value=self.mark("18-J1")):
            surveyed_plate = read_and_store_plate(self.registry, surveyed_photo, "test", self.scope)["plate"]
        photo_id = surveyed_plate["photoId"]
        self.assertNotEqual(canonical_plate["photoId"], photo_id)
        camera = {"pano": "test-camera", "point": {"lng": 101.93516, "lat": 2.75975}, "heading": 224, "pitch": -2, "zoom": 1}
        payload = {"address": ADDRESS, "street": STREET, "literal": "18-J1", "viewpoint": camera, "photoId": photo_id}
        self.assertEqual(store_photo_view(payload)["status"], "saved")

        def assert_paired(viewpoint):
            record, = list_map_addresses({}, self.registry)["records"]
            self.assertEqual(record["viewpoint"], viewpoint)
            detail = saved_map_entrance({"addressId": address_id}, self.registry)
            query = {"street": STREET, "houseNumber": "18", "postcode": "70200"}
            area = Point(entrance["lng"], entrance["lat"]).buffer(.00006)
            with patch("investigation.scan_nearby", return_value={"status": "no_coverage", "scanned": 0}):
                selection = investigate(STREET, "70200", self.scope["locality"], None, area, camera["point"],
                                        {"cancelled": Event(), "useAgent": False})
            for result in (detail, search_address_photos(query), selection["entrances"][0]):
                self.assertEqual(result["facade"]["photoId"], photo_id)
                self.assertEqual(result["viewpoint"], viewpoint)

        assert_paired(camera)
        # Keep a different saved angle of those same pixels under the canonical alias.
        with patch("address_photo_evidence.blind_transcribe", return_value=self.mark("18")):
            read_and_store_plate(self.registry, surveyed_photo, "test", canonical_scope)
        self.assertEqual(store_photo_view({"address": canonical_address, "street": alternate, "seed": seed,
                                           "literal": "18", "photoId": photo_id, "viewpoint": {**camera, "heading": 190}})["status"], "saved")
        save_map_entrance({"street": STREET, "houseNumber": "18", "entrance": entrance}, self.registry)
        latest = {**camera, "heading": 229}
        self.assertEqual(store_photo_view({**payload, "viewpoint": latest})["status"], "saved")
        assert_paired(latest)

    def test_only_agreeing_read_with_single_mark_keeps_same_facade_details(self):
        mark = {"text": "18-J1", "view": "full", "box": [510, 402, 555, 438], "surface": "pillar",
                "appearance": {"doorStyle": "Roller shutters", "storeys": None, "features": ["Blue band"]}}
        reread = {"text": "18-J1", "surface": "pillar", "box": [400, 400, 600, 600]}
        with patch("facade_transcription.ask_vision", side_effect=[{"marks": [mark]}, reread]):
            evidence = blind_transcribe(self.photo, "test")
        self.assertEqual(evidence["appearance"], {"doorStyle": "Roller shutters", "features": ["Blue band"]})
        self.assertNotEqual(evidence["box"], tuple(value * size / 1000 for value, size in
                                                   zip(mark["box"], (*self.photo.size, *self.photo.size))))
        with patch("facade_transcription.ask_vision", side_effect=[
            {"marks": [mark, {**mark, "box": [90, 405, 140, 438]}]}, reread,
        ]) as ask:
            evidence = blind_transcribe(self.photo, "test")
        self.assertIsNone(evidence)
        ask.assert_called_once()

        with patch("facade_transcription.ask_vision", side_effect=[{"marks": [mark]}, {**reread, "box": None}]):
            self.assertFalse(blind_transcribe(self.photo, "test")["agrees"])
        with patch("facade_transcription.ask_vision", side_effect=[
            {"marks": [mark]}, {**reread, "box": [10, 10, 45, 80]},
        ]):
            shifted = blind_transcribe(self.photo, "test")
        self.assertTrue(shifted["agrees"])
        self.assertNotIn("appearance", shifted)

    def test_unreadable_tight_crop_can_retry_without_using_the_first_answer(self):
        mark = {"text": "28", "view": "left", "box": [130, 515, 270, 578], "surface": "pillar",
                "appearance": {"doorStyle": "Roller shutters", "storeys": 2, "fullHeightBox": [120, 0, 900, 850]}}
        with patch("facade_transcription.ask_vision", side_effect=[
            {"marks": [mark]}, {"text": None, "surface": "pillar", "box": None},
            {"text": "28", "surface": "pillar", "box": [400, 400, 600, 600]},
        ]) as ask:
            evidence = blind_transcribe(self.photo, "test")
        self.assertTrue(evidence["agrees"])
        self.assertEqual(evidence["appearance"], {"doorStyle": "Roller shutters"})
        self.assertTrue(evidence["expandedCrop"])
        self.assertEqual(ask.call_args_list[1].args[4][0], ask.call_args_list[2].args[4][0])
        self.assertNotIn("28", ask.call_args_list[2].args[4][0]["text"])
