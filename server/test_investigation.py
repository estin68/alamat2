import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

from shapely.geometry import Point

from address_photo_evidence import photo_key
from alamat_codes import registry
from import_addresses import import_registry
from investigation import external_scope, investigate, investigation_request, manage_job, persist_match, scoped_records, start_job
from investigation_policy import passes_gate
from map_address_registry import list_map_addresses, save_map_entrance

STREET = "Jalan Desa Temiang 3"
LOCALITY = "Taman Desa Temiang"
NUMBER = "989"
ENTRANCE = {"lng": 101.934571, "lat": 2.760874}
FACADE = {"source": "owned test fixture", "photos": [{"image": "test-a"}, {"image": "test-b"}]}


class InvestigationTests(unittest.TestCase):
    def test_started_investigation_reads_local_imagery_without_public_discovery(self):
        with TemporaryDirectory() as folder, \
                patch.dict("os.environ", {"ALAMAT_ADDRESS_DB": str(Path(folder) / "empty.sqlite3")}), \
                patch("investigation.JOBS", {}), \
                patch("investigation.POOL.submit", side_effect=lambda run: run()), \
                patch("investigation.search_address_photos", return_value={"status": "not_found"}), \
                patch("investigation.scan_nearby", return_value={"status": "no_coverage", "scanned": 0}) as scan:
            started = start_job(lambda job: investigate(STREET, "70200", LOCALITY, NUMBER, None, ENTRANCE, job))
            completed = manage_job({"operation": "poll", "jobId": started["jobId"]})
        self.assertEqual(completed["status"], "complete")
        self.assertEqual(completed["result"]["status"], "no_coverage")
        scan.assert_called_once()
        self.assertFalse(scan.call_args.kwargs.get("discover_public", False))
        self.assertTrue(scan.call_args.kwargs["allow_vision"])

    def test_partial_scan_never_borrows_viewpoint_from_an_unrelated_uploaded_photo(self):
        attached = {"literal": "14", "viewpoint": {"point": ENTRANCE}, "photos": [{"image": "uploaded"}]}
        discovered = {"literal": "14", "photos": [{"image": "different-frame"}]}
        scan = {"status": "scan_incomplete", "scanned": 2, "plate": discovered}
        with TemporaryDirectory() as folder, \
                patch("investigation.registry_path", return_value=Path(folder) / "empty.sqlite3"), \
                patch("investigation.uploaded_plate", return_value=attached), \
                patch("investigation.search_address_photos", return_value={"status": "not_found"}), \
                patch("investigation.scan_nearby", return_value=scan):
            result = investigate(STREET, "70200", LOCALITY, "14", None, ENTRANCE,
                                 {"cancelled": Event(), "useAgent": False})
        self.assertEqual(result["plate"], discovered)
        self.assertNotIn("viewpoint", result["plate"])

    def test_a_reviewed_view_survives_area_scan_without_becoming_an_entrance(self):
        with TemporaryDirectory() as folder:
            db_path = Path(folder) / "registry.sqlite3"
            area = Point(ENTRANCE["lng"], ENTRANCE["lat"]).buffer(.00006)
            camera = {**ENTRANCE, "lat": ENTRANCE["lat"] + .0001}
            review = {"literal": "14", "viewpoint": {"pano": "verified-14", "point": camera,
                      "heading": 180, "pitch": -3, "zoom": .8}}
            distant = {**review, "literal": "16", "viewpoint": {
                **review["viewpoint"], "point": {**camera, "lng": camera["lng"] + .003},
            }}
            with registry(db_path, write=True) as db:
                db.execute("CREATE TABLE reviewed_street_views (postcode TEXT, locality TEXT, street TEXT, number TEXT, review TEXT)")
                db.executemany("INSERT INTO reviewed_street_views VALUES (?, ?, ?, ?, ?)", [
                    (*photo_key("70200", LOCALITY, STREET, "14"), json.dumps(review)),
                    (*photo_key("70200", LOCALITY, STREET, "16"), json.dumps(distant)),
                    (*photo_key("70201", LOCALITY, STREET, "18"), json.dumps(review)),
                ])
            self.assertFalse(area.covers(Point(camera["lng"], camera["lat"])))
            with patch.dict("os.environ", {"ALAMAT_ADDRESS_DB": str(db_path)}), \
                    patch("map_address_search.facade_references", return_value=[]), \
                    patch("investigation.search_address_photos", return_value={"status": "not_found"}), \
                    patch("investigation.scan_nearby", return_value={"status": "no_coverage", "scanned": 0}):
                job = {"cancelled": Event(), "useAgent": False}
                selected = investigate(STREET, "70200", LOCALITY, None, area, ENTRANCE, job)
                typed = investigate(STREET, "70200", LOCALITY, "14", None, ENTRANCE, job)
            self.assertEqual(selected["entrances"], [])
            self.assertEqual(selected["streetReviews"]["entries"], [{"number": "14", "review": typed["streetReview"]}])
            self.assertTrue(selected["streetReviews"]["geometry"]["paths"])
            self.assertEqual(typed["streetReview"], review)
            self.assertNotIn("entrance", typed)

    def test_shared_area_and_address_reuse_evidence(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "registry.sqlite3"
            area = Point(ENTRANCE["lng"], ENTRANCE["lat"]).buffer(.00006)
            observed = {"status": "matched", "scanned": 2, "observed": [NUMBER, "991"], "matches": {
                NUMBER: {"entrance": ENTRANCE, "facade": FACADE},
                "991": {"entrance": {**ENTRANCE, "lat": ENTRANCE["lat"] + .001}, "facade": FACADE},
            }}
            with patch("investigation.registry_path", return_value=path), \
                    patch.dict("os.environ", {"ALAMAT_ADDRESS_DB": str(path)}), \
                    patch("investigation.scan_nearby", return_value=observed) as scan:
                job = {"cancelled": Event(), "useAgent": False}
                first = investigate(STREET, "70200", LOCALITY, None, area, ENTRANCE, job)
                cached = investigate(STREET, "70200", LOCALITY, NUMBER, None, ENTRANCE, job)
            self.assertEqual(scan.call_count, 1)
            inside, = first["entrances"]
            self.assertEqual((inside["number"], inside["facade"]), (NUMBER, FACADE))
            self.assertEqual((cached["status"], cached["scanned"], cached["facade"]), ("verified", 0, FACADE))
            self.assertEqual(len(list_map_addresses({}, path)["records"]), 1)

    def test_distinct_postcodes_can_store_the_same_street_and_number(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "registry.sqlite3"
            result = {"entrance": ENTRANCE, "facade": FACADE}
            first = persist_match(path, {"postcode": "70200", "locality": LOCALITY}, STREET, NUMBER, result, pilot=False)
            second = persist_match(path, {"postcode": "70201", "locality": LOCALITY}, STREET, NUMBER, result, pilot=False)
            self.assertNotEqual(first, second)
            self.assertEqual(scoped_records(path, "70201", LOCALITY, STREET)[NUMBER]["addressId"], second)

    def test_area_retains_verified_entrances_when_new_photo_geometry_disagrees(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "registry.sqlite3"
            near = {**ENTRANCE, "lng": ENTRANCE["lng"] + .000014}
            area = Point(ENTRANCE["lng"], ENTRANCE["lat"]).buffer(.00006)
            for number, entrance in ((NUMBER, ENTRANCE), ("991", near)):
                save_map_entrance({"street": STREET, "houseNumber": number, "entrance": entrance}, path)
            with patch.dict("os.environ", {"ALAMAT_ADDRESS_DB": str(path)}):
                # One estimate is outside the attachment tolerance. The other
                # also falls within the tolerance of the neighboring door.
                for offset in (.000014, .000006):
                    with self.subTest(offset=offset):
                        observed = {"status": "matched", "scanned": 2, "matches": {
                            NUMBER: {"entrance": {**ENTRANCE, "lng": ENTRANCE["lng"] + offset}, "facade": FACADE},
                        }}
                        with patch("investigation.scan_nearby", return_value=observed):
                            job = {"cancelled": Event(), "useAgent": False}
                            result = investigate(STREET, "70200", LOCALITY, None, area, ENTRANCE, job)
                        found = {entry["number"]: entry for entry in result["entrances"]}
                        self.assertEqual(set(found), {NUMBER, "991"})
                        self.assertEqual(found[NUMBER]["point"], [ENTRANCE["lng"], ENTRANCE["lat"]])
                        self.assertEqual(found[NUMBER]["source"], "verified")
                        self.assertIsNone(found[NUMBER].get("facade"))

    def test_area_reuses_the_full_saved_building_footprint(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "registry.sqlite3"
            lng, lat = ENTRANCE["lng"], ENTRANCE["lat"]
            footprint = {"type": "Polygon", "coordinates": [[
                [lng - .00004, lat], [lng + .00004, lat], [lng + .00004, lat - .0002],
                [lng - .00004, lat - .0002], [lng - .00004, lat],
            ]]}
            camera = {"pano": "reviewed-camera", "point": {"lng": lng, "lat": lat + .00012},
                      "heading": 180, "pitch": -4, "zoom": 1.2}
            saved = save_map_entrance({"street": STREET, "houseNumber": NUMBER, "entrance": ENTRANCE,
                                       "footprint": footprint, "viewpoint": camera}, path)
            area = Point(lng, lat).buffer(.00006)
            with patch.dict("os.environ", {"ALAMAT_ADDRESS_DB": str(path)}), \
                    patch("map_address_search.facade_references", return_value=[]), \
                    patch("investigation.scan_nearby", return_value={"status": "no_coverage", "scanned": 0}):
                job = {"cancelled": Event(), "useAgent": False}
                result = investigate(STREET, "70200", LOCALITY, None, area, ENTRANCE, job)
            gate, = result["entrances"]
            self.assertEqual((gate["addressId"], gate["point"]), (saved["addressId"], [lng, lat]))
            self.assertEqual(gate["footprint"], footprint)
            self.assertEqual(gate["viewpoint"], {key: camera[key] for key in ("point", "heading", "pitch", "zoom")})
            self.assertFalse(area.covers(Point(*footprint["coordinates"][0][2])))

    def test_pilot_queries_prefer_the_official_gate_and_approach_over_a_scoped_record(self):
        scope = {"postcode": "70200", "locality": LOCALITY}
        approach = "Jalan Belakang"
        with TemporaryDirectory() as folder:
            path = Path(folder) / "registry.sqlite3"
            earlier = {**ENTRANCE, "lng": ENTRANCE["lng"] + .000035}
            persist_match(path, scope, STREET, NUMBER, {"entrance": earlier, "facade": FACADE}, pilot=False)
            import_registry({
                "coverage": {**scope, "locality": "Desa Temiang", "aliases": [LOCALITY]},
                "streets": [{"name": STREET}],
                "addresses": [{
                    "addressId": "field-checked", "street": STREET, "houseNumber": NUMBER,
                    "verification": {"entrance": ENTRANCE, "approachStreet": approach,
                                     "evidence": {"source": "field_check", "checkedAt": "2026-01-02T03:04:05Z"}},
                }],
            }, path)
            area = Point(ENTRANCE["lng"], ENTRANCE["lat"]).buffer(.00006)
            with patch.dict("os.environ", {"ALAMAT_ADDRESS_DB": str(path)}), \
                    patch("investigation.scan_nearby", return_value={"status": "no_coverage", "scanned": 0}), \
                    patch("map_address_search.facade_references", return_value=[]), \
                    patch("map_address_photos.lookup_batch", return_value=None):
                job = {"cancelled": Event(), "useAgent": False}
                result = investigate(STREET, "70200", LOCALITY, NUMBER, area, ENTRANCE, job)
                self.assertEqual((result["entrance"], result["approachStreet"]), (ENTRANCE, approach))
                gate, = result["entrances"]
                self.assertEqual(gate, {"number": NUMBER, "point": [ENTRANCE["lng"], ENTRANCE["lat"]],
                                        "source": "verified", "addressId": "field-checked", "approachStreet": approach})
                typed = investigate(STREET, "70200", LOCALITY, NUMBER, None, ENTRANCE, job, scope=())
                self.assertEqual((typed["entrance"], typed["approachStreet"]), (ENTRANCE, approach))
                self.assertNotIn("facade", typed)
                saved = save_map_entrance({"street": STREET, "houseNumber": NUMBER, "entrance": ENTRANCE}, path)
                self.assertEqual(saved["addressId"], "field-checked")

    def test_google_scope_needs_postcode_street_and_user_provided_locality_to_agree(self):
        query = "18 Jalan Desa Temiang 3, Taman Desa Temiang, 70200"
        seed = {"country": "MY", "postcode": "70200", "street": STREET, "locality": LOCALITY,
                "point": ENTRANCE, "houseNumber": "18"}
        self.assertEqual(external_scope(query, seed)["houseNumber"], "18")
        for changed in [{"postcode": "50100"}, {"street": "Jalan Desa Temiang 1"},
                        {"locality": ""}, {"houseNumber": "3"}, {"country": "SG"}]:
            with self.subTest(changed=changed):
                self.assertIsNone(external_scope(query, {**seed, **changed}))

    def test_matching_pilot_seed_uses_the_local_survey_without_external_road_geometry(self):
        typed = f"{NUMBER} {STREET}, {LOCALITY}, 70200 Seremban, side gate"
        seed = {"country": "MY", "postcode": "70200", "street": STREET, "locality": LOCALITY,
                "point": ENTRANCE, "houseNumber": NUMBER}
        with TemporaryDirectory() as folder:
            path = Path(folder) / "registry.sqlite3"
            save_map_entrance({"street": STREET, "houseNumber": NUMBER, "entrance": ENTRANCE}, path)
            download = Mock(return_value=[])
            job = {"cancelled": Event(), "useAgent": False}
            with patch.dict("os.environ", {"ALAMAT_ADDRESS_DB": str(path)}), \
                    patch("map_address_search.facade_references", return_value=[]), \
                    patch("map_address_photos.lookup_batch", return_value=None), \
                    patch("investigation.start_job", side_effect=lambda work, **kwargs: work(job)):
                result = investigation_request({"operation": "address", "address": typed, "seed": seed},
                                               None, None, download)
            download.assert_not_called()
            self.assertEqual((result["status"], result["entrance"]), ("verified", ENTRANCE))
            self.assertEqual(result["candidate"]["street"], STREET)

    def test_promotion_requires_zero_false_confirmations_and_no_coverage_drop(self):
        baseline = {"wrong": 0, "correct": 19, "cost": 1.0}
        self.assertTrue(passes_gate(baseline, {"wrong": 0, "correct": 19, "cost": .85}))
        self.assertTrue(passes_gate(baseline, {"wrong": 0, "correct": 20, "cost": 1.1}))
        self.assertFalse(passes_gate(baseline, {"wrong": 1, "correct": 20, "cost": .5}))
        self.assertFalse(passes_gate(baseline, {"wrong": 0, "correct": 18, "cost": .5}))


if __name__ == "__main__":
    unittest.main()
