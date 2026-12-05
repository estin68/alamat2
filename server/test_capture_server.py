import json
import math
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from itertools import pairwise
from pathlib import Path
from struct import pack
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree import ElementTree

from alephgeo import capture, dashboard, layers
from alephgeo.geo import clip, corners, extent, grid, tiles
from capture_cli import main as capture_cli
from capture_roads import CaptureRoadSource
from capture_server import AlamatDashboard, plan_frontage
from frontage import METERS_PER_DEGREE, frontage_road, search_bounds


def varint(value):
    output = bytearray()
    while value >= 128:
        output.append((value & 127) | 128)
        value >>= 7
    output.append(value)
    return bytes(output)


def field(number, value):
    if isinstance(value, bytes):
        return varint(8 * number + 2) + varint(len(value)) + value
    return varint(8 * number) + varint(value)


def pbf_fixture(points, ways, *, route_way=None):
    def signed(value):
        return 2 * abs(value) - (value < 0)

    def blob(label, payload):
        raw = field(1, payload)
        header = field(1, label) + field(3, len(raw))
        return pack('>I', len(header)) + header + raw

    def block(group):
        return blob(b'OSMData', field(1, strings) + field(2, group))

    labels = (b'', b'highway', b'residential', b'type', b'route', b'bus')
    strings = b''.join(field(1, text) for text in labels)
    nodes = b''.join(field(1, field(1, signed(i)) + field(8, signed(round(lat * 1e7)))
                         + field(9, signed(round(lon * 1e7)))) for i, (lat, lon) in enumerate(points, 1))
    roads = b''.join(field(3, field(1, i) + field(2, b'\x01') + field(3, b'\x02')
                         + field(8, b''.join(varint(signed(b - a)) for a, b in pairwise([0, *refs]))))
                     for i, refs in enumerate(ways, 1))
    data = blob(b'OSMHeader', field(4, b'OsmSchema-V0.6')) + block(nodes) + block(roads)
    if route_way is not None:
        route = (field(1, 10) + field(2, b'\x03\x04') + field(3, b'\x04\x05')
                 + field(8, b'\x00') + field(9, varint(signed(route_way))) + field(10, b'\x01'))
        data += block(field(4, route))
    return data


class CaptureStopTests(unittest.TestCase):
    def setUp(self):
        self.app = AlamatDashboard('.', '.', False)
        self.app.job = SimpleNamespace(id=1, state='running', folder=Path('aleph-new'), stop=Event())
        self.app.job_state = lambda: {'id': self.app.job.id, 'stopping': self.app.job.stop.is_set()}

    def stop(self, body):
        return self.app.handle('POST', ['api', 'stop'], {}, body)

    def test_stale_stop_keeps_the_current_capture_running(self):
        self.assertEqual(self.stop({'job': 1, 'capture': 'aleph-old'}), {'id': 1, 'stopping': False})
        self.assertFalse(self.app.job.stop.is_set())

    def test_matching_stop_and_dashboard_stop_work(self):
        self.assertTrue(self.stop({'job': 1, 'capture': 'aleph-new'})['stopping'])
        self.app.job.stop.clear()
        self.assertTrue(self.stop({})['stopping'])

    def test_planning_job_can_be_stopped_without_a_manifest(self):
        self.app.job.folder = None
        self.assertTrue(self.stop({'job': 1, 'capture': None})['stopping'])

    def test_stop_ignores_reused_job_id_with_a_different_request(self):
        self.app.job.folder = None
        self.app.job.request_id = 'new-request'
        self.assertFalse(self.stop({'job': 1, 'capture': None, 'requestId': 'old-request'})['stopping'])


class CaptureHandoffTests(unittest.TestCase):
    def test_repeated_handoff_reuses_the_same_download_for_the_request(self):
        polygon = [[101.93, 2.76], [101.931, 2.76], [101.931, 2.761], [101.93, 2.761]]
        request_id = '1a2b3333-abcd-1234-5678-a0b442372147'
        with TemporaryDirectory() as directory, patch('capture_server.capture.download') as download:
            app = AlamatDashboard(directory, directory, False)
            planned = app.plan(dict(polygon=polygon, options={'include': ['osm']}, requestId=request_id))
            app.job.thread.join(timeout=5)
            self.assertEqual(app.job_state()['requestId'], request_id)
            body = {'plan': planned['id'], 'requestId': request_id}
            started = app.capture(body)
            app.job.thread.join(timeout=5)
            replayed = app.capture(body)
            self.assertEqual(replayed['id'], started['id'])
            self.assertEqual(replayed['capture'], started['capture'])
            self.assertEqual(replayed['requestId'], request_id)
            download.assert_called_once()
            restarted = AlamatDashboard(directory, directory, False)
            self.assertEqual(restarted.handle('GET', ['api', 'capture-request', request_id], {}, None),
                             {'capture': started['capture']})

            resumed = restarted.resume(started['capture'])
            restarted.job.thread.join(timeout=5)
            self.assertEqual(resumed['requestId'], request_id)
            self.assertEqual(resumed['capture'], started['capture'])
            self.assertEqual(restarted.capture(body)['id'], resumed['id'])


class CapturePlanTests(unittest.TestCase):
    def street_plan(self, polygon, ways, cameras, reference=None, *, sources=('streetview',)):
        def data(bounds, **_kwargs):
            local_ways = [way for way in ways if any(clip(a, b, bounds) for a, b in pairwise(way['points']))]
            return local_ways, {'osm_data_at': None, 'source_url': 'local fixture'}

        client = SimpleNamespace(maps=SimpleNamespace(data=data))
        options = capture.settings({'include': list(sources), 'step': 10})
        coverage = [dict(pano_id=str(index), lat=lat, lon=lon) for index, (lat, lon) in enumerate(cameras)]
        with patch('capture_server.streetview.coverage', return_value=coverage):
            return plan_frontage(client, polygon, options, lambda *_args: None, reference)

    def test_frontage_street_plan_survives_empty_mesh_coverage(self):
        polygon = [(0, 0), (0, .001), (.001, .001), (.001, 0)]
        options = capture.settings({'include': ['streetview', 'mesh'], 'mesh_workers': 1})
        metadata = b'\x0a\x02\x10\x01\x15' + pack('<f', 6_371_000)
        client = SimpleNamespace(delay=0,
                                 maps=SimpleNamespace(data=lambda *_args, **_kwargs: ([], {})),
                                 get=lambda url, **_kwargs: metadata if url.endswith('PlanetoidMetadata') else b'')
        street = dict(mode='streetview', paths=[{'points': polygon[:2]}],
                      samples=[{'lat': 0, 'lon': 0}], full_sphere=True, results=[],
                      coverage=dict(available=1, gaps=[]), length=100)

        with patch('capture_server.streetview.plan', return_value=street):
            run = plan_frontage(client, polygon, options, lambda *_args: None)
        self.assertEqual(run['options']['include'], ['streetview', 'mesh'])
        self.assertEqual(run['stages'][0], street)
        self.assertEqual(run['stages'][1]['nodes'], [])
        preview = dashboard.preview(run)
        self.assertEqual(preview['stages']['streetview']['stops'], 1)
        self.assertEqual(preview['stages']['mesh']['nodes'], 0)

    def test_real_pbf_finds_frontage_when_both_way_nodes_are_outside_the_query(self):
        def location(x, y):
            return (y / METERS_PER_DEGREE, x / METERS_PER_DEGREE)

        points = [location(-200, 0), location(300, 0), location(50, -100), location(50, 5), location(50, 100)]
        polygon = corners(extent([location(0, 2), location(100, 10)]))
        reference = [list(reversed(location(x, 0))) for x in (0, 100)]
        cameras = [dict(pano_id=label, lat=lat, lon=lon) for label, (lat, lon) in
                   (('frontage', location(30, 0)), ('crossing', location(50, 5)))]
        options = capture.settings({'include': ['streetview'], 'step': 10})
        with TemporaryDirectory() as directory:
            snapshot = Path(directory) / 'roads.osm.pbf'
            snapshot.write_bytes(pbf_fixture(points, [(1, 2), (3, 4, 5)]))
            client = SimpleNamespace(cache_dir=Path(directory), check_cancel=lambda: None)
            source = client.maps = CaptureRoadSource(client)
            metadata = dict(osm_data_at=None, source_url='fixture')
            with patch.object(source, 'region', return_value=(snapshot, metadata)), \
                    patch.object(CaptureRoadSource, 'snapshot', None), \
                    patch('capture_server.streetview.coverage', return_value=cameras):
                for target in (reference, None):
                    stage, = plan_frontage(client, polygon, options, lambda *_: None, target)['stages']
                    self.assertEqual(stage['frontage']['status'], 'matched')
                    self.assertEqual([path['osm_id'] for path in stage['paths']], [1])
                    self.assertEqual([sample['pano_id'] for sample in stage['samples']], ['frontage'])

    def test_dashboard_osm_download_includes_crossing_road_nodes_and_route(self):
        def location(x, y):
            return (y / METERS_PER_DEGREE, x / METERS_PER_DEGREE)

        polygon = [location(0, 0), location(100, 0), location(0, 100)]
        points = [location(x, y) for x, y in ((-200, 15), (300, 15), (65, 75), (95, 75), (15, 25), (35, 25))]
        with TemporaryDirectory() as directory:
            output = Path(directory)
            snapshot = output / 'roads.osm.pbf'
            snapshot.write_bytes(pbf_fixture(points, [(1, 2), (3, 4), (5, 6)], route_way=1))
            app = AlamatDashboard(output, output, False)
            run = capture.plan(None, polygon, {'include': ['osm']}, lambda *_: None)
            metadata = dict(osm_data_at=None, source_url='fixture')
            with patch.object(CaptureRoadSource, 'region', return_value=(snapshot, metadata)), \
                    patch.object(CaptureRoadSource, 'snapshot', None):
                app.download(output, run)
                app.job.thread.join(timeout=5)
                self.assertEqual(app.job.state, 'done', app.job.error)

            filename = output / 'map.osm'
            elements = ElementTree.parse(filename).getroot()
            self.assertEqual([way.get('id') for way in elements.findall('way')], ['1', '3'])
            self.assertEqual({node.get('id') for node in elements.findall('node')}, {'1', '2', '5', '6'})
            self.assertEqual(elements.find("relation[@id='10']/member").attrib['ref'], '1')
            roads = [feature for feature in layers.osm(filename)['features'] if feature['properties']['kind'] == 'road']
            self.assertEqual(len(roads), 2)

    def test_copied_capture_command_exports_crossing_roads_on_both_edges(self):
        points = [(lat, lon) for lat in (0, .001, .0005, .0011) for lon in (-.002, .003)]
        with TemporaryDirectory() as directory:
            snapshot = Path(directory) / 'roads.osm.pbf'
            snapshot.write_bytes(pbf_fixture(points, [(1, 2), (3, 4), (5, 6), (7, 8)]))
            stdout, stderr = StringIO(), StringIO()
            args = ['capture', 'create', '--bbox', '0', '0', '.001', '.001', '--sources', 'osm',
                    '--yes', '-o', directory, '--json']
            metadata = dict(osm_data_at=None, source_url='fixture')
            with (patch.object(CaptureRoadSource, 'region', return_value=(snapshot, metadata)),
                  patch.object(CaptureRoadSource, 'snapshot', None),
                  redirect_stdout(stdout), redirect_stderr(stderr)):
                self.assertEqual(capture_cli(args), 0, stderr.getvalue())

            result = json.loads(stdout.getvalue())
            self.assertEqual(result['status'], 'complete')
            elements = ElementTree.parse(Path(result['folder']) / 'map.osm').getroot()
            self.assertEqual([way.get('id') for way in elements.findall('way')], ['1', '2', '3'])

    def test_interrupted_terminal_capture_can_resume_through_the_same_exporter(self):
        with TemporaryDirectory(prefix='alamat capture ') as directory:
            snapshot = Path(directory) / 'roads.osm.pbf'
            snapshot.write_bytes(pbf_fixture([(.0005, -.002), (.0005, .003)], [(1, 2)]))
            stdout, stderr = StringIO(), StringIO()
            args = ['capture', 'create', '--bbox', '0', '0', '.001', '.001', '--sources', 'osm',
                    '--yes', '-o', directory, '--json']

            def interrupt(*_):
                raise KeyboardInterrupt

            with (patch.dict(capture.STAGES, {'osm': interrupt}), redirect_stdout(stdout), redirect_stderr(stderr)):
                self.assertEqual(capture_cli(args), 130)
            folder = Path(json.loads(stdout.getvalue())['folder'])
            self.assertIn(f"npm run capture:resume -- '{folder}'", stderr.getvalue())
            metadata = dict(osm_data_at=None, source_url='fixture')
            with (patch.object(CaptureRoadSource, 'region', return_value=(snapshot, metadata)),
                  patch.object(CaptureRoadSource, 'snapshot', None),
                  redirect_stdout(StringIO()), redirect_stderr(StringIO())):
                self.assertEqual(capture_cli(['capture', 'resume', str(folder), '--yes', '--json']), 0)
            elements = ElementTree.parse(folder / 'map.osm').getroot()
            self.assertEqual([way.get('id') for way in elements.findall('way')], ['1'])

    def test_street_capture_follows_the_resolved_diagonal_frontage(self):
        bearing = math.radians(25)

        def point(x, y):
            return ((x * math.sin(bearing) + y * math.cos(bearing)) / METERS_PER_DEGREE,
                    (x * math.cos(bearing) - y * math.sin(bearing)) / METERS_PER_DEGREE)

        polygon = corners(extent([point(0, 0), point(42, 0), point(42, 11), point(0, 11)]))
        way = dict(id=1, points=[point(-5, -6), point(47, -6)], nodes=[10, 11],
                   tags={'highway': 'residential', 'name': 'Diagonal Street'})
        reference = [list(reversed(point(x, -6))) for x in (3, 39)]
        run = self.street_plan(polygon, [way], [point(0, -6), point(42, -6)], reference)
        self.assertEqual(run["polygon"], [list(point) for point in polygon])
        stage, = run["stages"]
        self.assertEqual(stage["frontage"], {"status": "matched", "name": "Diagonal Street"})
        self.assertEqual({sample["pano_id"] for sample in stage["samples"]}, {'0', '1'})

    def test_street_capture_keeps_both_connected_osm_ways(self):
        meters = METERS_PER_DEGREE
        polygon = corners((-5 / meters, 0, 5 / meters, 100 / meters))
        west, middle, east = [(15 / meters, x / meters) for x in (0, 50, 100)]
        tags = {'highway': 'residential', 'name': 'One Street'}
        ways = [dict(id=1, points=[west, middle], nodes=[1, 2], tags=tags),
                dict(id=2, points=[middle, east], nodes=[2, 3], tags=tags)]
        stage, = self.street_plan(polygon, ways, [middle])["stages"]
        self.assertEqual(stage["frontage"], {"status": "matched", "name": "One Street"})
        self.assertEqual({path["osm_id"] for path in stage["paths"]}, {1, 2})
        self.assertEqual(len(stage["samples"]), 1)

        ways[1]["nodes"] = [4, 3]
        self.assertEqual(frontage_road(polygon, ways, 'roads', search_bounds(polygon)), (None, 'none'))

    def test_connected_ways_can_be_unnamed_or_change_road_class(self):
        meters = METERS_PER_DEGREE
        polygon = corners((-5 / meters, 0, 5 / meters, 100 / meters))
        points = [(15 / meters, x / meters) for x in (0, 50, 100)]
        for name, classes in (('', ('residential', 'residential')),
                              ('One Street', ('residential', 'unclassified'))):
            with self.subTest(name=name, classes=classes):
                ways = [dict(id=i, points=points[i - 1:i + 1], nodes=[i, i + 1],
                             tags={'highway': highway, 'name': name})
                        for i, highway in enumerate(classes, 1)]
                stage, = self.street_plan(polygon, ways, [points[1]])["stages"]
                self.assertEqual(stage["frontage"], {"status": "matched", "name": name})
                self.assertEqual({path["highway"] for path in stage["paths"]}, set(classes))
                self.assertEqual(len(stage["samples"]), 1)

    def test_perpendicular_unnamed_spur_does_not_break_the_frontage(self):
        def location(x, y):
            return (y / METERS_PER_DEGREE, x / METERS_PER_DEGREE)

        polygon = corners(extent([location(0, -5), location(100, 5)]))
        west, middle, east = [location(x, 15) for x in (0, 50, 100)]
        tags = {'highway': 'residential'}
        ways = [dict(id=1, points=[west, middle], nodes=[1, 2], tags=tags),
                dict(id=2, points=[middle, east], nodes=[2, 3], tags=tags),
                dict(id=3, points=[middle, location(50, -25)], nodes=[2, 4], tags=tags)]
        cameras = [location(25, 15), middle, location(75, 15), location(50, 9)]
        for reference in (None, [list(reversed(point)) for point in (west, middle, east)]):
            with self.subTest(reference=reference):
                stage, = self.street_plan(polygon, ways, cameras, reference)['stages']
                self.assertEqual(stage['frontage'], {'status': 'matched', 'name': ''})
                self.assertEqual({path['osm_id'] for path in stage['paths']}, {1, 2})
                self.assertEqual({sample['pano_id'] for sample in stage['samples']}, {'0', '1', '2'})

    def test_supplied_frontage_continues_across_an_unnamed_way_on_the_same_layer(self):
        meters = METERS_PER_DEGREE
        polygon = corners((-5 / meters, 0, 5 / meters, 100 / meters))
        points = [(15 / meters, x / meters) for x in (0, 50, 100)]
        reference = [list(reversed(point)) for point in points]
        ways = [
            dict(id=1, points=points[:2], nodes=[1, 2], tags={'highway': 'residential', 'name': 'One Street'}),
            dict(id=2, points=points[1:], nodes=[2, 3], tags={'highway': 'residential'}),
        ]
        stage, = self.street_plan(polygon, ways, [points[1]], reference)['stages']
        self.assertEqual(stage['frontage'], {'status': 'matched', 'name': 'One Street'})
        self.assertEqual({path['osm_id'] for path in stage['paths']}, {1, 2})
        self.assertEqual(len(stage['samples']), 1)

        parallel = dict(id=3, points=[(21 / meters, lon) for _, lon in points], nodes=[4, 5, 6],
                        tags={'highway': 'residential', 'name': 'Parallel Street'})
        stage, = self.street_plan(polygon, [*ways, parallel], [points[1], parallel['points'][1]], reference)['stages']
        self.assertEqual(stage['frontage'], {'status': 'matched', 'name': 'One Street'})
        self.assertEqual({path['osm_id'] for path in stage['paths']}, {1, 2})
        self.assertEqual([sample['pano_id'] for sample in stage['samples']], ['0'])

        for tags in ({'layer': '1'}, {'name': 'Other Street'}):
            with self.subTest(tags=tags):
                ways[1]['tags'] = {'highway': 'residential', **tags}
                self.assertEqual(frontage_road(polygon, ways, 'roads', search_bounds(polygon), reference), (None, 'none'))

    def test_curved_reference_follows_the_bend_and_excludes_the_straight_road(self):
        def location(x, y):
            return (y / METERS_PER_DEGREE, x / METERS_PER_DEGREE)

        polygon = corners(extent([location(0, 2), location(160, 28)]))
        curve = [location(0, 0), location(80, 21), location(160, 0)]
        straight = [location(0, -6), location(160, -6)]
        ways = [dict(id=1, points=curve, nodes=[1, 2, 3],
                     tags={'highway': 'residential', 'name': 'Bent Road'}),
                dict(id=2, points=straight, nodes=[4, 5],
                     tags={'highway': 'residential', 'name': 'Straight Road'})]
        reference = [list(reversed(point)) for point in curve]
        stage, = self.street_plan(polygon, ways, [location(80, 21), location(80, -6)], reference)["stages"]
        self.assertEqual(stage["frontage"], {"status": "matched", "name": "Bent Road"})
        self.assertEqual(stage["coverage"]["available"], 2)
        self.assertEqual([sample["pano_id"] for sample in stage["samples"]], ['0'])
        self.assertEqual(stage["paths"][stage["samples"][0]["path_index"]]["osm_id"], 1)

    def test_curved_reference_excludes_a_returning_leg_with_the_same_way_id(self):
        def location(x, y):
            return (y / METERS_PER_DEGREE, x / METERS_PER_DEGREE)

        polygon = corners(extent([location(0, 2), location(160, 28)]))
        frontage = [location(0, 0), location(80, 21), location(160, 0)]
        way = dict(id=1, points=[*frontage, location(180, -5), location(15, -5)], nodes=[1, 2, 3, 4, 5],
                   tags={'highway': 'residential', 'name': 'Bent Road'})
        cameras = [location(80, 21), location(80, -5), location(156, -4.7)]
        reference = [list(reversed(point)) for point in frontage]
        stage, = self.street_plan(polygon, [way], cameras, reference)['stages']
        self.assertEqual(stage['frontage'], {'status': 'matched', 'name': 'Bent Road'})
        self.assertEqual(stage['coverage']['available'], 3)
        self.assertEqual([sample['pano_id'] for sample in stage['samples']], ['0'])
        self.assertLess(stage['length'], 175)

    def test_nearby_road_outside_the_capture_corridor_still_claims_its_own_camera(self):
        def location(x, y):
            return (y / METERS_PER_DEGREE, x / METERS_PER_DEGREE)

        polygon = corners(extent([location(0, 2), location(100, 13)]))
        frontage = [location(0, 0), location(100, 0)]
        ways = [dict(id=1, points=frontage, nodes=[1, 2],
                     tags={'highway': 'residential', 'name': 'Frontage'}),
                dict(id=2, points=[location(0, -9), location(100, -9)], nodes=[3, 4],
                     tags={'highway': 'residential', 'name': 'Adjacent Road'})]
        stage, = self.street_plan(polygon, ways, [location(40, 0), location(60, -6)],
                                  [list(reversed(point)) for point in frontage])["stages"]
        self.assertEqual(stage["coverage"]["available"], 2)
        self.assertEqual([sample["pano_id"] for sample in stage["samples"]], ['0'])

    def test_matching_loads_competing_roads_just_beyond_the_frontage_search(self):
        def location(x, y):
            return (y / METERS_PER_DEGREE, x / METERS_PER_DEGREE)

        polygon = corners(extent([location(0, 0), location(100, 10)]))
        frontage = [location(0, 40), location(100, 40)]
        ways = [dict(id=1, points=frontage, nodes=[1, 2],
                     tags={'highway': 'residential', 'name': 'Frontage'}),
                dict(id=2, points=[location(0, 46), location(100, 46)], nodes=[3, 4],
                     tags={'highway': 'residential', 'name': 'Adjacent Road'})]
        reference = [list(reversed(point)) for point in frontage]
        stage, = self.street_plan(polygon, ways, [location(30, 40), location(70, 44.3)], reference)['stages']
        self.assertEqual(stage['frontage'], {'status': 'matched', 'name': 'Frontage'})
        self.assertEqual(stage['coverage']['available'], 2)
        self.assertEqual([sample['pano_id'] for sample in stage['samples']], ['0'])

    def test_unresolved_frontage_does_not_capture_the_cross_street(self):
        def location(x, y):
            return (y / METERS_PER_DEGREE, x / METERS_PER_DEGREE)

        polygon = corners(extent([location(0, 0), location(100, 10)]))
        north = [location(0, 20), location(100, 20)]
        south = [location(0, -10), location(100, -10)]
        ways = [dict(id=i, points=points, nodes=[2 * i, 2 * i + 1], tags={'highway': 'residential', 'name': name})
                for i, (name, points) in enumerate((('Cross Street', [location(50, -20), location(50, 30)]),
                                                    ('North Street', north), ('South Street', south)), 1)]
        cameras = [location(50, 5)]
        reference = [list(reversed(point)) for point in north]
        for paths, target, status in ((ways[:1], reference, 'none'), (ways[:1], None, 'none'),
                                      (ways, None, 'ambiguous')):
            with self.subTest(status=status):
                run = self.street_plan(polygon, paths, cameras, target, sources=('streetview', 'satellite'))
                street, satellite = run['stages']
                self.assertEqual(street['frontage'], {'status': status})
                self.assertEqual(street['paths'], [])
                self.assertEqual(street['samples'], [])
                self.assertEqual(satellite['mode'], 'satellite')
                self.assertEqual(run['polygon'], [list(point) for point in polygon])
                self.assertEqual(dashboard.preview(run)['stages']['streetview']['stops'], 0)

        # A broad area capture can still sample roads intersecting the selected polygon.
        broad = corners(extent([location(0, -50), location(100, 50)]))
        stage, = self.street_plan(broad, ways[:1], cameras)['stages']
        self.assertEqual([sample['pano_id'] for sample in stage['samples']], ['0'])

        short = corners(extent([location(45, 4), location(55, 6)]))
        stage, = self.street_plan(short, ways[:1], cameras)['stages']
        self.assertEqual(stage['frontage'], {'status': 'none'})
        self.assertEqual(stage['samples'], [])


class FrontageTests(unittest.TestCase):
    def setUp(self):
        meters = METERS_PER_DEGREE
        self.polygon = [(-5 / meters, 0), (-5 / meters, 100 / meters), (5 / meters, 100 / meters), (5 / meters, 0)]

    def choose_road(self, points):
        way = dict(id=1, points=[(y / METERS_PER_DEGREE, x / METERS_PER_DEGREE) for x, y in points],
                   nodes=list(range(len(points))), tags={'highway': 'residential', 'name': 'Test Road'})
        return frontage_road(self.polygon, [way], 'roads', search_bounds(self.polygon))

    def test_overlapping_road_segments_do_not_double_the_coverage(self):
        self.assertEqual(self.choose_road([(0, 15), (30, 15), (30, 18), (0, 18)]), (None, 'none'))

    def test_long_parallel_road_still_matches(self):
        road, status = self.choose_road([(10, 15), (90, 15)])
        self.assertEqual(status, 'matched')
        self.assertEqual(road['way_ids'], [1])

    def test_matched_corridor_near_the_date_line_has_only_valid_tiles(self):
        offset = 179.999982 - 100 / METERS_PER_DEGREE
        polygon = [(lat, lon + offset) for lat, lon in self.polygon]
        points = [(15 / METERS_PER_DEGREE, offset), (15 / METERS_PER_DEGREE, 179.999982)]
        way = dict(id=1, points=points, nodes=[1, 2], tags={'highway': 'residential'})
        road, status = frontage_road(polygon, [way], 'roads', search_bounds(polygon))
        self.assertEqual(status, 'matched')
        columns = [tile['x'] for tile in tiles(grid(road['polygon'], 17))]
        self.assertTrue(columns)
        self.assertLess(max(columns), 2 ** 17)
