import json
import tempfile
import unittest
from pathlib import Path
from threading import Event
from time import monotonic
from unittest.mock import patch

from PIL import Image
from shapely.geometry import MultiLineString, Point, box

from facade_index import checked_index_match, import_batch, lookup_batch, match_readings, read_frame, scan_nearby, scan_steps
from investigation import investigate
from map_address_photos import search_address_photos
from map_address_registry import save_map_entrance


class FacadeIndexTests(unittest.TestCase):
    street = "Jalan Desa Temiang 1"
    road = MultiLineString([[(-10, 0), (40, 0)]])
    footprint = box(-1, 9, 1, 18)

    def observation(self, x, heading, image_id, coded=True):
        return {"number": "18A", "point": Point(x, 0), "heading": heading,
                "capturedAt": "2026-11-27T10:00:00+08:00", "digest": image_id,
                "image": "data:image/jpeg;base64,test", "box": [.3, .4, .1, .1], "coded": coded}

    def match(self, readings, footprints=None):
        return match_readings(readings, self.road, footprints or [self.footprint],
                              lambda p: {"lng": p.x, "lat": p.y}, "test fixtures", self.street)

    def test_incomplete_area_scan_keeps_one_photo_reread_with_its_source(self):
        before = self.observation(-6, 45, "first", coded=False)
        after = {**before, "physical": True, "literal": "18A-J1"}
        frames = [(Path("."), "Original archive", {"point": Point(-6, 0), "kind": "perspective"}),
                  (Path("."), "Unreadable archive", {"point": Point(6, 0), "kind": "perspective"})]
        history = []
        with tempfile.TemporaryDirectory() as folder, \
                patch("facade_index.index_path", return_value=Path(folder) / "cache.sqlite"), \
                patch("facade_index.cached_frame", side_effect=[[before], None]) as local, \
                patch("facade_index.read_frame", return_value=[after]) as vision:
            steps = scan_steps(frames, self.street, None, self.road, [self.footprint], lambda x, y: (x, y),
                               lambda p: {"lng": p.x, "lat": p.y}, monotonic() + 35, "balanced",
                               None, True, 0, 0, "fixture", history.append)
            next(steps)
            state = steps.send((1, False))
            self.assertIn({"view": 1, "canEnlarge": True, "repeat": True}, state["views"])
            state = steps.send((1, True))
            self.assertEqual(state["lastView"]["readings"], ["18A-J1"])
            self.assertFalse(any(option["view"] == 1 for option in state["views"]))
            with self.assertRaises(StopIteration) as finished:
                steps.send(None)
        result = finished.exception.value
        self.assertEqual((result["status"], result["scanned"]), ("scan_incomplete", 1))
        clue, = result["plateClues"]
        self.assertEqual((clue["number"], clue["plate"]["source"]), ("18A", "Original archive"))
        self.assertEqual(clue["plate"]["photos"][0]["source"], "Original archive")
        self.assertNotIn("matches", result)
        self.assertEqual([entry["view"] for entry in history], [1, 1])
        self.assertEqual(local.call_count, 2)
        vision.assert_called_once()

    def test_area_scan_can_reread_an_unlocated_plain_plate_without_marking_an_entrance(self):
        before = {**self.observation(-6, 45, "first", coded=False), "heading": None}
        after = {**before, "physical": True, "literal": "18A"}
        frames = [(Path("."), "Original archive", {"point": Point(-6, 0), "kind": "unlocated"})]
        with tempfile.TemporaryDirectory() as folder, \
                patch("facade_index.index_path", return_value=Path(folder) / "cache.sqlite"), \
                patch("facade_index.cached_frame", return_value=[before]), \
                patch("facade_index.read_frame", return_value=[after]) as vision:
            steps = scan_steps(frames, self.street, None, self.road, [self.footprint], lambda x, y: (x, y),
                               lambda p: {"lng": p.x, "lat": p.y}, monotonic() + 35, "balanced",
                               None, True, 0, 0, "fixture", None)
            initial = next(steps)
            self.assertFalse(initial["views"][0]["canEnlarge"])
            state = steps.send((1, False))
            self.assertEqual(state["views"], [{"view": 1, "canEnlarge": True, "repeat": True}])
            with self.assertRaises(StopIteration) as finished:
                steps.send((1, True))
        result = finished.exception.value
        self.assertEqual(result["matches"], {})
        self.assertEqual(result["plateClues"][0]["number"], "18A")
        vision.assert_called_once()

    def test_unused_photo_source_is_excluded_from_matched_evidence(self):
        first = {**self.observation(-6, 45, "first"), "source": "Camera one"}
        second = {**self.observation(6, 315, "second"), "source": "Camera two"}
        duplicate = {**first, "heading": None, "source": "Unused archive"}
        result = self.match([first, second, duplicate])
        self.assertEqual(result["facade"]["source"], "Camera one · Camera two")
        self.assertEqual([photo["source"] for photo in result["facade"]["photos"]], ["Camera one", "Camera two"])

    def test_wider_reread_uses_its_localized_box_for_the_bearing(self):
        mark = {"text": "18A-J1", "agrees": True, "surface": "pillar", "expandedCrop": True,
                "box": (194, 142, 206, 158)}
        camera = {"filename": "frontage.jpg", "kind": "perspective", "point": Point(-6, 0),
                  "heading": 45, "pitch": 0, "fov": 70, "capturedAt": "2026-11-27T10:00:00+08:00"}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder).resolve()
            Image.new("RGB", (400, 300)).save(path / "frontage.jpg")
            with patch.dict("os.environ", {"OPENAI_API_KEY": "fixture"}), \
                    patch("facade_index.find_facade_numbers", return_value=[]), \
                    patch("facade_transcription.blind_transcribe", return_value=mark):
                reading, = read_frame(path, camera, self.street, vision_deadline=monotonic() + 9)
        self.assertTrue(reading["physical"])
        self.assertEqual(reading["literal"], "18A-J1")
        self.assertAlmostEqual(reading["heading"], 45)

    def test_two_distinct_cameras_intersect_the_same_frontage(self):
        result = self.match([self.observation(-6, 45, "first"), self.observation(6, 315, "second")])
        self.assertEqual(result["status"], "matched")
        self.assertAlmostEqual(result["entrance"]["lat"], 6)
        self.assertEqual(result["approachStreet"], self.street)
        self.assertEqual(len(result["facade"]["photos"]), 2)

    def test_local_cameras_can_look_across_the_same_road(self):
        readings = [{**self.observation(x, angle, str(x)), "point": Point(x, -3)}
                    for x, angle in [(-6, 45), (6, 315)]]
        result = self.match(readings)
        self.assertEqual(result["status"], "matched")
        self.assertAlmostEqual(result["entrance"]["lat"], 3)

    def test_same_photo_and_uncoded_digits_stay_unverified(self):
        first = self.observation(-6, 45, "first")
        self.assertEqual(self.match([first, self.observation(6, 315, "first")])["status"], "needs_evidence")
        self.assertEqual(self.match([first, self.observation(6, 315, "second", coded=False)])["status"], "needs_evidence")

    def test_same_number_on_two_different_frontages_is_ambiguous(self):
        readings = [self.observation(x, angle, str(x)) for x, angle in [(-6, 45), (6, 315), (20, 45), (32, 315)]]
        result = self.match(readings, [self.footprint, box(25, 9, 27, 18)])
        self.assertEqual(result["status"], "ambiguous")

    def test_blocks_intersection_behind_other_frontages_even_in_an_older_index(self):
        readings = [self.observation(-8, 45, "west"), self.observation(8, 315, "east")]
        old_match = self.match(readings)
        self.assertEqual(old_match["status"], "matched")
        blockers = [self.footprint, box(-5.5, 2, -4, 4.5), box(4, 2, 5.5, 4.5)]
        self.assertEqual(self.match(readings, blockers)["status"], "needs_evidence")
        with patch("facade_index.road_scope", return_value=("70200", self.road, lambda x, y: (x, y), None, blockers)):
            self.assertEqual(checked_index_match(json.dumps(old_match), self.street)["status"], "needs_evidence")

    def test_import_indexes_reads_and_lookup_does_not_scan_captures(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = root / "batch.json"
            manifest.write_text(json.dumps({"street": self.street, "source": "test fixtures", "permission": "owned",
                                            "frames": []}))
            frames = [{}, {}]
            readings = [[self.observation(-6, 45, "first")], [self.observation(6, 315, "second")]]
            coordinate = lambda point: {"lng": point.x, "lat": point.y}
            with patch("facade_index.road_scope", return_value=("70200", self.road, lambda x, y: (x, y), coordinate, [self.footprint])), \
                    patch("facade_index.load_frames", return_value=frames), patch("facade_index._reader", return_value=True), \
                    patch("facade_index.read_frame", side_effect=readings):
                self.assertEqual(import_batch(manifest, root / "index.db"), {"frames": 2, "readNumbers": 1, "matched": 1})
            found = lookup_batch(self.street, "18A", "70200", root / "index.db")
            self.assertEqual((found["status"], found["indexed"]), ("matched", 2))
            self.assertEqual(lookup_batch(self.street, "18", "70200", root / "index.db")["status"], "not_found")
            with patch("map_address_photos.verified_result", return_value=None), \
                    patch("map_address_photos.lookup_batch", return_value=found) as index:
                query = {"street": self.street, "houseNumber": "18A", "postcode": "70200"}
                self.assertEqual(search_address_photos(query, root), found)
                index.return_value = None
                self.assertEqual(search_address_photos(query, root)["status"], "not_found")

    def test_verified_gate_only_uses_index_evidence_for_the_same_door(self):
        entrance = {"lng": 101.9353, "lat": 2.7598}
        query = {"street": self.street, "houseNumber": "18A", "postcode": "70200"}
        snapshot = {"status": "matched", "street": self.street, "facade": {"photos": [{}, {}]}}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "registry.sqlite3"
            saved = save_map_entrance({**{key: query[key] for key in ("street", "houseNumber")}, "entrance": entrance}, path)
            neighbor = {**entrance, "lng": entrance["lng"] + .000014}
            save_map_entrance({"street": self.street, "houseNumber": "16", "entrance": neighbor}, path)
            with patch.dict("os.environ", {"ALAMAT_ADDRESS_DB": str(path)}), \
                    patch("investigation.scan_nearby", return_value={"status": "no_coverage", "scanned": 0}), \
                    patch("map_address_search.facade_references", return_value=[]), \
                    patch("map_address_photos.lookup_batch") as batch:
                area = Point(entrance["lng"], entrance["lat"]).buffer(.00006)
                job = {"cancelled": Event(), "useAgent": False}
                for offset, attaches in ((-.000005, True), (.000006, False), (.000014, False)):
                    with self.subTest(offset=offset):
                        indexed = {**snapshot, "entrance": {**entrance, "lng": entrance["lng"] + offset}}
                        batch.side_effect = lambda _, number, postcode: indexed if number == query["houseNumber"] else None
                        result = search_address_photos(query)
                        self.assertEqual(result["status"], "verified")
                        self.assertEqual(result["entrance"], entrance)
                        self.assertEqual(result["addressId"], saved["addressId"])
                        self.assertEqual(result.get("facade"), snapshot["facade"] if attaches else None)
                        selected = investigate(self.street, "70200", "Taman Desa Temiang", None, area, entrance, job)
                        proof, = (gate for gate in selected["entrances"] if gate["number"] == query["houseNumber"])
                        self.assertEqual(proof.get("facade"), result.get("facade"))

    def test_unindexed_frames_are_read_near_the_reference_before_farther_frames(self):
        first = self.observation(-6, 45, "first")
        second = self.observation(6, 315, "second")
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            batch = root / "test-drive"
            batch.mkdir()
            incomplete = root / "incomplete-drive"
            incomplete.mkdir()
            (incomplete / "batch.json").write_text('{"source":"test", "permission":"owned", "frames":[]}')
            (batch / "batch.json").write_text(json.dumps({
                "street": self.street, "source": "test fixtures", "permission": "owned",
                "frames": [
                    {"file": name, "lng": lng, "lat": 0, "heading": heading, "fov": 70,
                     "capturedAt": "2026-11-27T10:00:00+08:00"}
                    for name, lng, heading in [("east.jpg", 6, 315), ("west.jpg", -6, 45), ("far.jpg", 30, 315)]
                ],
            }))
            for image in ("west.jpg", "east.jpg", "far.jpg"):
                (batch / image).write_bytes(b"camera fixture")
            coordinate = lambda point: {"lng": point.x, "lat": point.y}
            with patch.dict("os.environ", {"ALAMAT_FACADE_BATCH_ROOT": str(root), "ALAMAT_FACADE_INDEX": str(root / "index.db")}), \
                    patch("facade_index.road_scope", return_value=("70200", self.road, lambda x, y: (x, y), coordinate, [self.footprint])), \
                    patch("facade_index._reader", return_value=True), \
                    patch("facade_index.read_frame", side_effect=[[first], [second], []]) as reader:
                result = scan_nearby(self.street, "18A", "70200", {"lng": -7, "lat": 0})
                neighbor = scan_nearby(self.street, "20A", "70200", {"lng": 9, "lat": 0})
            self.assertEqual([call.args[1]["filename"] for call in reader.call_args_list], ["west.jpg", "east.jpg", "far.jpg"])
            self.assertEqual((result["status"], result["scanned"]), ("matched", 3))
            self.assertAlmostEqual(result["entrance"]["lat"], 6)
            self.assertEqual((neighbor["status"], neighbor["references"][0]["number"]), ("not_found", "18A"))

            (root / "index.db").write_bytes(b"corrupt database")
            with patch.dict("os.environ", {"ALAMAT_FACADE_BATCH_ROOT": str(root), "ALAMAT_FACADE_INDEX": str(root / "index.db")}), \
                    patch("facade_index.road_scope", return_value=("70200", self.road, lambda x, y: (x, y), coordinate, [self.footprint])), \
                    patch("facade_index._reader", return_value=True), \
                    patch("facade_index.read_frame", side_effect=[[first], [second], []]):
                fresh = scan_nearby(self.street, "18A", "70200", {"lng": -7, "lat": 0})
            self.assertEqual((fresh["status"], fresh["scanned"]), ("matched", 3))
