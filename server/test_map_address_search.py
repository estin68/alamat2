import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from entrance_review import survey_area
from local_house_ocr import parse_street_plate
from map_address_photos import search_address_photos
from shapely.geometry import MultiLineString
from map_address_search import entrance_references, search_map_address, street_evidence
from street_capture_ocr import street_captures
from PIL import Image


class MapAddressSearchTests(unittest.TestCase):
    def search(self, address):
        return search_map_address({"address": address})

    def test_incomplete_address_uses_postcode_locality_and_real_number_evidence(self):
        result = self.search("14 taman desa temiang 70200 seremban nsdk")
        self.assertEqual((result["postcode"], result["city"], result["houseNumber"]), ("70200", "Seremban", "14"))
        self.assertFalse(result["streetSpecified"])
        self.assertGreater(len(result["candidates"]), 1)
        first = result["candidates"][0]
        self.assertEqual((first["street"], first["reference"]), ("Jalan Desa Temiang 1", "10"))
        self.assertEqual(result["state"], "Negeri Sembilan")
        self.assertTrue(first["paths"])
        self.assertNotEqual(first["roadPoint"], first["point"])
        self.assertEqual(first["roadPoint"], self.search("99 Jalan Desa Temiang 1, 70200 Seremban")["candidates"][0]["roadPoint"])
        self.assertEqual(first["references"], [{"number": "10", "point": first["point"]}])
        self.assertTrue(all("observed" not in candidate for candidate in result["candidates"]))

    def test_full_address_only_returns_the_specified_street(self):
        result = self.search("No. 10 Jln Desa Temiang 1, 70200 Seremban, N.S.D.K.")
        self.assertTrue(result["streetSpecified"])
        candidate, = result["candidates"]
        self.assertEqual((candidate["street"], candidate["observed"]), ("Jalan Desa Temiang 1", "10"))

    def test_complete_surveyed_street_requires_explicit_postcode(self):
        result = self.search("18 Jalan Desa Temiang 1 70200")
        self.assertEqual(result, self.search("18 Jalan Desa Temiang 1, Taman Desa Temiang, 70200 Seremban"))
        for query in ("8 Jalan Desa Temiang 1", "8 Jalan Desa Temiang 1 7020", "8 Taman Desa Temiang", "No. 70200 Jalan Desa Temiang 1"):
            self.assertEqual(self.search(query)["reason"], "missing_postcode")
        self.assertEqual(self.search("Jalan Desa Temiang 1")["status"], "outside_survey")
        self.assertEqual(self.search("18 Jalan 1")["status"], "outside_survey")
        self.assertEqual(self.search("18 Jalan Desa Temiang 1, 43000 Kajang")["reason"], "conflicting_postcode")

    def test_approximate_street_name_does_not_bypass_postcode_validation(self):
        candidate, = self.search("10 Jalan Desa Temian 1, 70200 Seremban")["candidates"]
        self.assertEqual(candidate["street"], "Jalan Desa Temiang 1")
        self.assertEqual(self.search("10 Jalan Desa Temian 1, 43000 Seremban")["reason"], "conflicting_postcode")
        self.assertEqual(self.search("Jalan Desa Temian 1, 10, 7020 Seremban")["reason"], "missing_postcode")

    def test_street_number_can_use_local_shorthand_with_the_neighborhood(self):
        result = self.search("14, Jalan 1, Taman Desa Temiang, 70200 Seremban NSDK")
        self.assertTrue(result["streetSpecified"])
        self.assertEqual([candidate["street"] for candidate in result["candidates"]], ["Jalan Desa Temiang 1"])
        ordered = self.search("70200 Seremban, Taman Desa Temiang, Jalan 1, No. 10")
        self.assertEqual(ordered, self.search("10 Jalan 1, Taman Desa Temiang, 70200 Seremban"))
        self.assertEqual(self.search("14 Jalan 1 70200 Seremban")["status"], "outside_survey")

    def test_postcode_alone_and_unrelated_places_keep_place_search(self):
        self.assertEqual(self.search("14 70200 Seremban")["status"], "outside_survey")
        self.assertEqual(self.search("70200 Taman Desa Temiang")["status"], "outside_survey")
        self.assertEqual(self.search("14 Taman Desa Temiang, 43000 Kajang")["reason"], "conflicting_postcode")

    def test_number_range_is_supported_by_same_street_and_parity(self):
        _, _, roads, _, references = survey_area()
        original, = references
        other = {**original, "street": "Jalan Desa Temiang 2", "houseNumber": "18"}
        same = {**original, "houseNumber": "18"}
        opposite = {**original, "houseNumber": "17"}
        street = original["street"]
        self.assertNotIn("numberRange", street_evidence(street, "14", roads, [original, other, opposite]))
        clue = street_evidence(street, "14", roads, [original, same, other])
        self.assertEqual(clue["numberRange"], [10, 18])
        self.assertNotIn("observed", clue)

    def test_number_can_include_the_matching_jalan_code_on_a_physical_plate(self):
        self.assertEqual(parse_street_plate("16-J1", "Jalan Contoh 1"), ("16", True))
        self.assertEqual(parse_street_plate("34A.J2.", "Jalan Contoh 2"), ("34A", True))
        self.assertEqual(parse_street_plate("No. 92", "Jalan Contoh 1"), ("92", False))
        with self.assertRaises(ValueError):
            parse_street_plate("16-J2", "Jalan Contoh 1")

    def test_search_reads_each_eligible_photo_before_picking_the_requested_number(self):
        coverage, _, roads, _, _ = survey_area()
        road = next(road for road in roads if road["name"] == "Jalan Desa Temiang 1")
        lng, lat = road["coordinates"][1]
        view = {"point": {"lng": lng, "lat": lat}, "heading": 185, "pitch": 0, "zoom": 1.2}
        query = {"street": road["name"], "postcode": coverage["postcode"], "houseNumber": "16"}
        with TemporaryDirectory() as folder, patch("map_address_photos.verified_result", return_value=None), \
                patch("map_address_photos.lookup_batch", return_value=None):
            root = Path(folder)
            for label in ("first", "second"):
                (root / f"{label}.jpg").write_bytes(b"testing file selection")
                (root / f"{label}.json").write_text(json.dumps({
                    "street": road["name"], "viewpoint": view, "permission": "owned", "source": "fixture",
                }))
            with patch("map_address_photos.read_photo", side_effect=[(number, {}) for number in ["12", "16"]]) as reader:
                self.assertEqual(search_address_photos(query, root), {
                    "status": "matched", "scanned": 2, "street": road["name"], "viewpoint": view,
                    "plate": {"source": "fixture", "photos": [{}]},
                })
                self.assertEqual(reader.call_count, 2)

    def test_neighborhood_search_keeps_duplicate_numbers_on_different_streets_ambiguous(self):
        coverage, _, roads, _, _ = survey_area()
        query = {"street": None, "postcode": coverage["postcode"], "houseNumber": "16A"}
        with TemporaryDirectory() as folder, patch("map_address_photos.verified_result", return_value=None), \
                patch("map_address_photos.lookup_batch", return_value=None):
            root = Path(folder)
            for label in ("1", "2"):
                street = f"Jalan Desa Temiang {label}"
                road = next(road for road in roads if road["name"] == street)
                lng, lat = road["coordinates"][1]
                view = {"point": {"lng": lng, "lat": lat}, "heading": 180, "pitch": 0, "zoom": 1.2}
                (root / f"{label}.jpg").write_bytes(b"testing file selection")
                (root / f"{label}.json").write_text(json.dumps({
                    "street": street, "viewpoint": view, "permission": "owned", "source": "fixture",
                }))
            with patch("map_address_photos.read_photo", side_effect=[(number, {}) for number in ["16A", "16A"]]):
                self.assertEqual(search_address_photos(query, root), {"status": "ambiguous", "scanned": 2})
            with patch("map_address_photos.read_photo", side_effect=[(number, {}) for number in ["16A", "12"]]):
                self.assertEqual(search_address_photos(query, root)["street"], "Jalan Desa Temiang 1")

    def test_photo_search_skips_unattributed_images(self):
        coverage, _, roads, _, _ = survey_area()
        street = "Jalan Desa Temiang 1"
        lng, lat = next(road for road in roads if road["name"] == street)["coordinates"][1]
        view = {"point": {"lng": lng, "lat": lat}, "heading": 180, "pitch": 0, "zoom": 1.2}
        query = {"street": street, "houseNumber": "18", "postcode": coverage["postcode"]}
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for label in ("first", "second", "third"):
                (root / f"{label}.jpg").write_bytes(b"testing file selection")
                (root / f"{label}.json").write_text(json.dumps({
                    "street": street, "viewpoint": view, "permission": "owned", "source": "test photos",
                }))
            (root / "unattributed.jpg").write_bytes(b"testing file selection")
            (root / "unattributed.json").write_text(json.dumps({"street": street, "viewpoint": view}))
            with patch("map_address_photos.verified_result", return_value=None), patch("map_address_photos.lookup_batch", return_value=None):
                with patch("map_address_photos.read_photo", side_effect=[(number, {}) for number in ["16", "17", "28"]]):
                    self.assertEqual(search_address_photos(query, root), {
                        "status": "not_found", "scanned": 3,
                    })
                with patch("map_address_photos.read_photo", side_effect=[(number, {}) for number in ["16", "17", "18"]]):
                    self.assertEqual(search_address_photos(query, root), {
                        "status": "matched", "scanned": 3, "street": street, "viewpoint": view,
                        "plate": {"source": "test photos", "photos": [{}]},
                    })

    def test_photo_index_can_be_read_when_the_address_registry_is_unavailable(self):
        query = {"street": "Jalan Desa Temiang 1", "houseNumber": "18", "postcode": "70200"}
        indexed = {"status": "matched", "street": query["street"], "facade": {}}
        with TemporaryDirectory() as folder, \
                patch("map_address_photos.verified_result", side_effect=sqlite3.DatabaseError), \
                patch("map_address_photos.lookup_batch", return_value=indexed):
            self.assertEqual(search_address_photos(query, Path(folder)), indexed)

    def test_photo_lookup_accepts_existing_indexed_requests_and_rejects_retired_modes(self):
        query = {"street": "Jalan Desa Temiang 1", "houseNumber": "18", "postcode": "70200"}
        with TemporaryDirectory() as folder, patch("map_address_photos.verified_result", return_value=None), \
                patch("map_address_photos.lookup_batch", return_value=None):
            for payload in (query, {**query, "indexedOnly": True}):
                self.assertEqual(search_address_photos(payload, Path(folder)), {"status": "not_found", "scanned": 0})
        for option in ({"indexedOnly": False}, {"scanNearby": True}, {"searchPoint": {}}):
            with self.subTest(option=option), self.assertRaises(ValueError):
                search_address_photos({**query, **option})

    def test_single_licensed_photo_returns_a_real_crop_without_an_entrance(self):
        _, _, roads, _, _ = survey_area()
        street = "Jalan Desa Temiang 1"
        lng, lat = next(road for road in roads if road["name"] == street)["coordinates"][1]
        view = {"point": {"lng": lng, "lat": lat}, "heading": 180, "pitch": 0, "zoom": 1.2}
        query = {"street": street, "houseNumber": "18", "postcode": "70200"}
        with TemporaryDirectory() as folder:
            root = Path(folder)
            Image.new("RGB", (400, 300), "red").save(root / "sample.jpg")
            (root / "sample.json").write_text(json.dumps({
                "street": street, "viewpoint": view, "permission": "owned", "source": "fixture",
            }))
            with patch("map_address_photos.verified_result", side_effect=sqlite3.DatabaseError), \
                    patch("map_address_photos.lookup_batch", side_effect=sqlite3.DatabaseError), \
                    patch("map_address_photos.find_local_number", return_value=("18", (150, 90, 210, 125), None)):
                result = search_address_photos(query, root)
        self.assertEqual((result["status"], result["plate"]["source"]), ("matched", "fixture"))
        self.assertNotIn("entrance", result)
        photo, = result["plate"]["photos"]
        self.assertTrue(photo["detail"].startswith("data:image/jpeg;base64,"))
        self.assertNotEqual(photo["image"], photo["detail"])

    def test_verified_and_facade_anchors_are_independent(self):
        facade = {"point": [101, 2], "number": "18", "source": "facade"}
        gate = {**facade, "source": "verified", "addressId": "field-checked", "approachStreet": "Jalan Belakang"}
        with patch("map_address_search.facade_references", return_value=[facade]) as photos, \
                patch("map_address_search.official_references", return_value=({}, set())) as official:
            scope = {"postcode": "70200"}
            street = "Jalan Desa Temiang 1"
            self.assertEqual(entrance_references(scope, street), [facade])
            official.return_value = ({}, {"18"})
            self.assertEqual(entrance_references(scope, street), [])
            official.side_effect = sqlite3.DatabaseError
            self.assertEqual(entrance_references(scope, street), [facade])
            official.side_effect = None
            official.return_value = ({"18": gate}, set())
            photos.side_effect = sqlite3.DatabaseError
            self.assertEqual(entrance_references(scope, street), [gate])

    def test_capture_discovery_requires_license_and_deduplicates_camera_views(self):
        _, _, roads, _, _ = survey_area()
        street = "Jalan Desa Temiang 1"
        paths = [road["coordinates"] for road in roads if road["name"] == street]
        road = MultiLineString(paths)
        lng, lat = paths[0][1]
        with TemporaryDirectory() as folder:
            root = Path(folder)
            capture = root / "aleph-example"
            views = capture / "streetview" / "photos"
            views.mkdir(parents=True)
            photo = views / "000001_left.jpg"
            Image.new("RGB", (1024, 576)).save(photo)
            properties = {"lon": lng, "lat": lat, "path_name": street, "status": "saved", "width": 1024,
                          "heading": 180, "pitch": 0, "fov": 75, "pano_id": "captured-camera",
                          "filename": str(photo.relative_to(capture))}
            manifest = views.parent / "photos.geojson"
            features = [{"properties": properties}] * 2
            manifest.write_text(json.dumps({"features": features}))
            self.assertEqual(street_captures(root, street, road), [])
            metadata = {"permission": "owned", "source": "fixture", "capturedAt": "2026-11-27T10:00:00+08:00"}
            manifest.write_text(json.dumps({"metadata": metadata, "features": features}))
            (_, found_photo, view), = street_captures(root, street, road)
            self.assertEqual((found_photo, view["heading"], view["source"]), (photo.resolve(), 180, "fixture"))


if __name__ == "__main__":
    unittest.main()
