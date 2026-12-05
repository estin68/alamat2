import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from shapely.geometry import box, mapping, shape

from house_survey_http import get
from house_survey_recorded import recorded_addresses
from house_survey_store import SurveyStore


class RecordedAlamatTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        self.store = SurveyStore(folder / 'survey.db', folder / 'evidence')
        self.registry = folder / 'registry.db'
        self.archive = folder / 'old-surveys.db'
        env = patch.dict(os.environ, {'ALAMAT_SURVEY_DB': str(self.archive)})
        env.start()
        self.addCleanup(env.stop)

    def run_row(self, name, created, parent=None, state='completed', source='google', area=None):
        with self.store.write() as db:
            db.execute('INSERT INTO survey_runs(id,nonce,spec,source,area,start,parent,state,created,updated) '
                       'VALUES(?,?,\'{}\',?,?,\'{}\',?,?,?,?)',
                       (name, name, source, json.dumps(area or mapping(box(100, 2, 100.02, 2.02))), parent, state, created, created))

    def house(self, run, house, order, result, reviews=(), x=None, *, footprint=None, gate=None, partial=False, street=None):
        x = 100 + order * .001 if x is None else x
        footprint = footprint if footprint is not None else box(x, 2, x + .001, 2.001)
        anchor = footprint.representative_point()
        target = {'anchor': {'lng': anchor.x, 'lat': anchor.y}, 'geometry': mapping(footprint)}
        if street:
            target['street'] = street
        if gate:
            target['gateBoundary'] = {'point': gate, 'views': [{'sha256': 'evidence'}],
                                      'uncertainEdges': [list(footprint.exterior.coords)] if partial else []}
        with self.store.write() as db:
            db.execute('INSERT INTO survey_houses(run,id,seq,target,result,read_done) VALUES(?,?,?,?,?,?)',
                       (run, house, order, json.dumps(target), json.dumps(result) if result else None, bool(result)))
            for review in reviews:
                db.execute('INSERT INTO survey_reviews(run,house,record,created) VALUES(?,?,?,1)', (run, house, json.dumps(review)))

    def records(self):
        return recorded_addresses(self.store, self.registry)['records']

    def test_revisions_repeated_selections_and_literal_status(self):
        self.run_row('original', 1)
        self.house('original', 'corner', 1, {'reason': 'confirmed', 'plate': '68'})
        self.house('original', 'retired', 2, {'reason': 'confirmed', 'plate': '68'})
        self.run_row('new', 2, 'original')
        self.house('new', 'corner', 1, {'reason': 'confirmed', 'plate': '68'})
        self.house('new', 'next', 2, {'reason': 'unreadable', 'prediction': {'plate': '66'}})
        self.house('new', 'letters', 3, {'reason': 'confirmed', 'plate': 'B44'})
        self.house('new', 'partial', 4, {'reason': 'partial_plate', 'visiblePrefix': '29', 'readsAgreed': True, 'ownershipVerified': True})
        self.run_row('independent', 3)
        self.house('independent', 'letters', 1, {'reason': 'confirmed', 'plate': 'B44'})
        self.run_row('unfinished', 4, 'new', state='paused')
        self.house('unfinished', 'pending', 1, None)
        self.run_row('fixture', 5, source='fixture')
        self.house('fixture', 'sample', 1, {'reason': 'confirmed', 'plate': '900'})
        with patch('house_survey_http.survey_service') as service, patch('house_survey_http.registry_path', return_value=self.registry):
            service.return_value.store = self.store
            records = get('/api/surveys/recorded-addresses', '')['records']
        self.assertEqual({r['houseId']: (r['kind'], r['plate']) for r in records}, {
            'corner': ('confirmed', '68'), 'next': ('predicted', '66'), 'letters': ('confirmed', 'B44'), 'partial': ('partial', '29')})
        self.assertEqual(len(records), 4)
        self.assertFalse(self.registry.exists())

    def test_manual_number_and_revoked_prediction_survive_location_only_review(self):
        self.run_row('read', 1)
        self.house('read', 'third', 3, {'reason': 'partial_plate', 'visiblePrefix': '29', 'ownershipVerified': True, 'readsAgreed': True},
                   [{'action': 'corrected', 'literal': '29'}, {'action': 'located'}])
        self.house('read', 'rejected', 4, {'reason': 'unreadable', 'prediction': {'plate': '27'}},
                   [{'action': 'rejected'}, {'action': 'located'}])
        self.house('read', 'uncertain', 5, {'reason': 'partial_plate', 'visiblePrefix': '25', 'readsAgreed': True})
        self.assertEqual([(r['houseId'], r['kind'], r['plate']) for r in self.records()], [('third', 'confirmed', '29')])

    def test_known_number_survives_a_later_miss_but_not_withdrawal_or_a_moved_gate(self):
        self.run_row('old', 1)
        for order, key in enumerate(('known', 'withdrawn', 'moved'), 1):
            self.house('old', key, order, {'reason': 'confirmed', 'plate': str(order)})
        self.run_row('new', 2, 'old')
        self.house('new', 'known', 1, {'reason': 'unreadable', 'prediction': {'plate': '11'}})
        self.house('new', 'withdrawn', 2, {'reason': 'unreadable'}, [{'action': 'rejected'}])
        self.house('new', 'moved', 3, {'reason': 'unreadable'}, x=100.011)
        self.assertEqual([(r['houseId'], r['plate'], r['runId']) for r in self.records()], [('known', '1', 'old')])
        references = recorded_addresses(self.store, self.registry, for_survey='new')
        self.assertEqual([r['houseId'] for r in references['records']], ['known'])
        self.assertEqual(references['outlines'], [])
        self.run_row('later', 3)
        self.house('later', 'additional', 4, {'reason': 'confirmed', 'plate': '25'})
        updated = recorded_addresses(self.store, self.registry, for_survey='new')
        self.assertEqual({r['plate'] for r in updated['records']}, {'1', '25'})

    def test_recorded_map_uses_the_matching_full_archived_footprint_for_a_number(self):
        self.run_row('selected', 1)
        self.house('selected', '59', 3, {'reason': 'confirmed', 'plate': '59'},
                   footprint=box(100.000024, 2.000004, 100.000069, 2.000068),
                   gate={'lng': 100.000055, 'lat': 2.000012}, partial=True)
        self.house('selected', 'next', 4, None, footprint=box(100.000075, 2.000003, 100.000125, 2.000175),
                   gate={'lng': 100.0001, 'lat': 2.00001})
        proper = box(100.000025, 2.00001, 100.000075, 2.000181)
        neighbor = box(100.000075, 2.000003, 100.000125, 2.000175)
        saved = {'id': 'archive:found', 'kind': 'outline', 'plate': None,
                 'anchor': {'lng': 100.00005, 'lat': 2.0001}, 'geometry': mapping(proper), 'street': 'Jalan 2'}
        with patch('house_survey_recorded.archive_layout', return_value=[saved]):
            data = recorded_addresses(self.store, self.registry)
        (number,) = data['records']
        self.assertEqual((number['plate'], number['houseId'], number['runId']), ('59', '59', 'selected'))
        self.assertTrue(shape(number['geometry']).equals(proper))
        self.assertEqual(number['street'], 'Jalan 2')
        (next_house,) = data['outlines']
        self.assertTrue(shape(next_house['geometry']).equals(neighbor))
        self.assertFalse(shape(next_house['geometry']).overlaps(shape(number['geometry'])))

    def test_ambiguous_legacy_frame_cannot_join_two_next_door_entrances(self):
        self.run_row('selected', 1)
        first = box(100.00002, 2.000004, 100.00007, 2.000065)
        second = box(100.00007, 2.000004, 100.00012, 2.000065)
        self.house('selected', 'first', 1, {'reason': 'confirmed', 'plate': '59'},
                   footprint=first, gate={'lng': 100.00005, 'lat': 2.00001}, partial=True)
        self.house('selected', 'second', 2, None, footprint=second,
                   gate={'lng': 100.0001, 'lat': 2.00001}, partial=True)
        merged = box(100.00002, 2.000003, 100.00012, 2.000101)
        saved = {'id': 'archive:merged', 'kind': 'outline', 'plate': None,
                 'anchor': {'lng': 100.00005, 'lat': 2.000065}, 'geometry': mapping(merged), 'street': 'Jalan 2'}
        with patch('house_survey_recorded.archive_layout', return_value=[saved]):
            data = recorded_addresses(self.store, self.registry)
        self.assertTrue(shape(data['records'][0]['geometry']).equals(first))
        self.assertEqual([entry['houseId'] for entry in data['outlines']], ['second'])

    def test_a_number_keeps_its_gate_pin_when_the_partial_outline_crosses_two_homes(self):
        self.run_row('selected', 1)
        gate = {'lng': 100.00005, 'lat': 2.00001}
        self.house('selected', '65', 1, {'reason': 'confirmed', 'plate': '65'},
                   footprint=box(100.000017, 2.000004, 100.000085, 2.000065), gate=gate, partial=True)
        saved = [{'id': 'archive:' + str(n), 'kind': 'outline', 'plate': None,
                  'anchor': {'lng': lng + .000025, 'lat': 2.00011}, 'street': 'Jalan 2',
                  'geometry': mapping(box(lng, 2.000005, lng + .00005, 2.00015))}
                 for n, lng in enumerate((100, 100.00005))]
        with patch('house_survey_recorded.archive_layout', return_value=saved):
            data = recorded_addresses(self.store, self.registry)
        (reading,) = data['records']
        self.assertEqual((reading['plate'], reading['anchor'], reading['geometry']), ('65', gate, None))
        self.assertTrue(reading['frontageReview'])
        self.assertEqual([r['id'] for r in data['outlines']], ['archive:0', 'archive:1'])

    def test_previous_replay_does_not_plot_a_photographed_number_at_an_adjacent_house(self):
        self.run_row('new', 1)
        self.house('new', 'correct', 1, {'reason': 'confirmed', 'plate': '58'},
                   footprint=box(100, 2, 100.00005, 2.00015), street='Jalan 3')
        neighbor = box(100.00005, 2, 100.0001, 2.00015)
        self.house('new', 'next', 2, {'reason': 'unreadable', 'prediction': {'plate': '56'}}, footprint=neighbor)
        replayed = {'id': 'archive:replay', 'kind': 'confirmed', 'plate': '58', 'street': 'Jalan 3',
                    'anchor': {'lng': 100.000075, 'lat': 2.00007}, 'geometry': mapping(neighbor)}
        with patch('house_survey_recorded.archive_layout', return_value=[replayed]):
            data = recorded_addresses(self.store, self.registry)
        self.assertEqual([(r['kind'], r['plate']) for r in data['records']], [('confirmed', '58'), ('predicted', '56')])
        self.assertEqual(data['outlines'], [])

    def test_neighbor_overlap_preserves_the_gate_and_flags_the_trimmed_edge(self):
        self.run_row('documented', 1)
        self.house('documented', 'first', 1, {'reason': 'confirmed', 'plate': '59'},
                   footprint=box(100.00002, 2.000004, 100.000075, 2.00016))
        self.run_row('alternate', 2)
        self.house('alternate', 'next', 1, None, footprint=box(100.00006, 2.000004, 100.00012, 2.00016),
                   gate={'lng': 100.000105, 'lat': 2.00001})
        data = recorded_addresses(self.store, self.registry)
        (parcel,) = data['outlines']
        self.assertEqual(parcel['houseId'], 'next')
        self.assertTrue(parcel['uncertainEdges'])
        first, second = [shape(x['geometry']) for x in [data['records'][0], parcel]]
        self.assertTrue(second.is_valid)
        self.assertLess(first.intersection(second).area / second.area, .001)

    def test_independent_surveys_make_one_record_per_matching_gate(self):
        self.run_row('earlier', 1)
        self.run_row('later', 2)
        gate = {'lng': 100.000021, 'lat': 2.000003}
        close = {'lng': 100.000022, 'lat': 2.000004}
        full = box(100, 2, 100.000048, 2.00018)
        self.house('earlier', 'full', 1, {'reason': 'confirmed', 'plate': '37'}, footprint=full, gate=gate)
        self.house('later', 'tiny', 3, {'reason': 'confirmed', 'plate': '37'},
                   footprint=box(100.000002, 2.000001, 100.000045, 2.00006), gate=close, partial=True)
        self.house('later', 'wrong_guess', 1, {'reason': 'unreadable', 'prediction': {'plate': '39'}},
                   footprint=box(100.000050, 2, 100.000098, 2.00016), gate={'lng': 100.00008, 'lat': 2.00001})
        self.house('earlier', 'same_number_elsewhere', 2, {'reason': 'confirmed', 'plate': '37'}, x=100.014)
        data = recorded_addresses(self.store, self.registry)
        self.assertEqual(len(data['records']), 3)
        numbered = next(r for r in data['records'] if r['houseId'] == 'tiny')
        self.assertEqual(numbered['runId'], 'later')
        self.assertEqual(numbered['evidenceHouses'], [
            {'runId': 'later', 'houseId': 'tiny', 'order': 3},
            {'runId': 'earlier', 'houseId': 'full', 'order': 1},
        ])
        self.assertTrue(shape(numbered['geometry']).equals(full))
        self.assertEqual(data['outlines'], [])

    def test_map_respects_review_time_after_a_wrong_reverse_read_and_skips_retired_siblings(self):
        self.run_row('original', 1)
        self.house('original', 'house', 1, {'reason': 'unreadable'})
        self.house('original', 'retained', 2, {'reason': 'confirmed', 'plate': '25'})
        self.run_row('sibling', 2, 'original', state='paused')
        self.house('sibling', 'house', 1, {'reason': 'confirmed', 'plate': '29'})
        self.run_row('settled', 3, 'original')
        self.house('settled', 'house', 1, {'reason': 'confirmed', 'plate': 'J4', 'predictionVerifiedAt': .5,
                                        'prediction': {'plate': '23'}}, [{'action': 'unreadable', 'reason': 'unreadable'}])
        self.house('settled', 'retained', 2, {'reason': 'unreadable'})
        actual = [(r['houseId'], r['kind'], r['plate']) for r in self.records()]
        self.assertEqual(actual, [('house', 'predicted', '23'), ('retained', 'confirmed', '25')])
        # Remove the review from this fixture so the old sibling's reading is the only stale input.
        with self.store.write() as db:
            db.execute("DELETE FROM survey_reviews WHERE run='settled'")
            db.execute("UPDATE survey_houses SET result=? WHERE run='settled' AND id='house'",
                       (json.dumps({'reason': 'unreadable', 'prediction': {'plate': '23'}}),))
        self.assertEqual([(r['houseId'], r['kind'], r['plate']) for r in self.records()], actual)

    def test_registry_gate_needs_matching_literal_and_location_to_join(self):
        self.run_row('read', 1)
        self.house('read', 'house', 1, {'reason': 'confirmed', 'plate': '14'})
        pin = {'lng': 100.0015, 'lat': 2.0005}
        registered = [{'id': 'same', 'street': 'Jalan A', 'houseNumber': '14', 'entrance': pin},
                      {'id': 'elsewhere', 'street': 'Jalan B', 'houseNumber': '14', 'entrance': {'lng': 101, 'lat': 3}}]
        with patch('house_survey_recorded.list_map_addresses', return_value={'records': registered}):
            entries = self.records()
        self.assertEqual([(r['addressId'], r['kind']) for r in entries], [('same', 'confirmed'), ('elsewhere', 'registered')])
        self.assertTrue(entries[0]['geometry'])
        self.assertIsNone(entries[1]['geometry'])
        self.assertEqual(entries[1]['anchor'], registered[1]['entrance'])

    def test_latest_stored_frames_survive_missing_plates_and_overlapping_selections(self):
        first_area = mapping(box(100, 2, 100.01, 2.01))
        other_area = mapping(box(100.009, 2, 100.03, 2.01))
        self.run_row('numbered', 1, area=first_area)
        self.house('numbered', 'confirmed29', 1, {'reason': 'confirmed', 'plate': '29'})
        self.run_row('old-preview', 2, state='outlined', area=first_area)
        self.house('old-preview', 'retired', 1, None, x=100.007)
        self.run_row('new-preview', 3, state='outlined', area=mapping(box(100, 2, 100.01, 2.01).reverse()))
        self.house('new-preview', 'alternate-29', 1, None, x=100.00105)
        self.house('new-preview', 'still-no-number', 2, None)
        self.run_row('another-street', 4, state='completed', area=other_area)
        self.house('another-street', 'unread', 1, {'reason': 'unreadable'}, x=100.022)
        self.run_row('cancelled', 5, state='cancelled', area=other_area)
        self.house('cancelled', 'aborted', 1, None, x=100.023)
        data = recorded_addresses(self.store, self.registry)
        self.assertEqual([(r['houseId'], r['plate']) for r in data['records']], [('confirmed29', '29')])
        self.assertEqual({r['houseId'] for r in data['outlines']}, {'still-no-number', 'unread'})
        self.assertTrue(all(r['plate'] is None and r['kind'] == 'outline' and r['geometry'] for r in data['outlines']))

    def test_google_archive_fills_uncovered_houses_only_in_its_own_registry(self):
        self.run_row('current', 1)
        self.house('current', 'known', 1, {'reason': 'confirmed', 'plate': '68'})
        def archived(slot, x, *, basis='visible_walls'):
            return {'street': 'Jalan Test', 'slotId': slot, 'rowId': 'row', 'branch': 1, 'side': 1, 'station': x,
                    'point': {'lng': x + .0005, 'lat': 2.0005}, 'geometry': mapping(box(x, 2, x + .001, 2.001)),
                    'countBasis': basis, 'status': 'pending' if basis else 'gap'}
        with sqlite3.connect(self.archive) as db:
            db.execute('CREATE TABLE survey_household_revisions(namespace, street, revision, data)')
            rows = [('Jalan Test', 1, [archived('obsolete', 100.08)]),
                    ('Jalan Test', 2, [archived('duplicate', 100.001), archived('archive-only', 100.006), archived('gap', 100.01, basis=None)]),
                    ('osm:test', 1, [archived('other-provider', 100.09)])]
            db.executemany('INSERT INTO survey_household_revisions VALUES(?,?,?,?)',
                           [(str(self.registry.resolve()), street, revision, json.dumps({'households': items})) for street, revision, items in rows])
        data = recorded_addresses(self.store, self.registry)
        self.assertEqual([r['id'] for r in data['outlines']], ['archive:saved-archive-only'])
        self.assertEqual(data['outlines'][0]['street'], 'Jalan Test')
        other = recorded_addresses(self.store, self.registry.with_name('another-registry.db'))
        self.assertEqual(other['outlines'], [])
