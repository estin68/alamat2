import assert from 'node:assert/strict';
import test from 'node:test';
import { areaFeature } from '../src/area.js';
import { doorEstimate, reviewedDoorTarget, savedDoorViewProof, streetPreviewArea, streetPreviewSearch } from '../src/doorSearch.js';
import { lookupStreetAddress } from '../src/addressLookup.js';

const xy = (east, north = 0) => [101 + east / 111_320, north / 111_320];
const foot = (center, side = 1, width = 6) => [
  xy(center - width / 2, side * 5), xy(center + width / 2, side * 5),
  xy(center + width / 2, side * 14), xy(center - width / 2, side * 14), xy(center - width / 2, side * 5),
];
const ref = (number, x, y, source = 'verified') => ({ number: String(number), point: xy(x, y), source });
const survey = {
  point: xy(20), paths: [[xy(0), xy(78)]],
  buildings: [20, 28, 36, 44].flatMap((x) => [foot(x), foot(x, -1)]),
  entranceReferences: [ref(10, 20, 6), ref(16, 44, 6)],
};

test('recovers withheld houses by their order between neighbors on the same side', () => {
  for (const [number, wanted] of [['12', 28], ['14', 36]]) {
    const estimate = doorEstimate(survey, number);
    assert.deepEqual(estimate.range, ['10', '16']);
    assert.deepEqual(estimate.preferred, { lng: xy(wanted)[0], lat: xy(wanted, 9.5)[1] });
    assert.equal(estimate.collection.features.filter((f) => f.properties.preferred).length, 1);
  }
});

test('does not prefer an entrance across a junction, on a different side, or in a joined roof', () => {
  const junction = doorEstimate({ ...survey, junctions: [xy(34)] }, '14');
  assert.equal(junction.preferred, null);
  const otherSide = doorEstimate({ ...survey, entranceReferences: [ref(10, 20, 6), ref(16, 44, -6)] }, '14');
  assert.equal(otherSide.preferred, null);
  const merged = doorEstimate({ ...survey, buildings: [foot(32, 1, 24)] }, '14');
  assert.equal(merged.preferred, null);
  const knownDoorsOnly = doorEstimate({ ...survey, buildings: [foot(20), foot(44)] }, '14');
  assert.equal(knownDoorsOnly.buildings, 0);
});

test('centreline points show candidates, off-road points may prefer one roof, and conflicting records stay broad', () => {
  const noKnownGates = { ...survey, entranceReferences: [] };
  const possible = doorEstimate(noKnownGates, '14', [ref(14, 36, 1, 'provider')]);
  assert.ok(possible.buildings >= 2);
  assert.equal(possible.preferred, null);
  const rooftop = doorEstimate(noKnownGates, '14', [ref(14, 36, 10, 'provider')]);
  assert.ok(rooftop.preferred);
  const conflict = doorEstimate(noKnownGates, '14', [ref(14, 36, 10), ref(14, 44, -10)]);
  assert.equal(conflict.conflict, true);
  assert.equal(conflict.preferred, null);
});

test('a neighboring rooftop hit does not override a different supported door', () => {
  const estimate = doorEstimate(survey, '12', [ref(12, 35, 10, 'provider')]);
  assert.equal(estimate.conflict, true);
  assert.equal(estimate.preferred, null);
  assert.equal(estimate.buildings, 2);
});

test('a single photo or a survey observation can seed a scan without becoming a door', () => {
  const road = { paths: [[xy(0), xy(160)]], point: xy(80) };
  const [lng, lat] = xy(30, 2);
  const estimate = doorEstimate(road, '12', [], [], { camera: { lng, lat } });
  assert.equal(estimate.hasScanAnchor, true);
  assert.equal(estimate.preferred, null);
  assert.ok(Math.abs(estimate.point.lng - lng) < 2 / 111_320);
  assert.ok(estimate.bounds[2] - estimate.bounds[0] < 60 / 111_320);
  assert.equal(doorEstimate({ ...road, observed: '12' }, '12').hasScanAnchor, true);
});

test('conflicting physical evidence withholds a preferred door while retaining the range', () => {
  const estimate = doorEstimate(survey, '12', [], [], { ambiguous: true });
  assert.deepEqual(estimate.range, ['10', '16']);
  assert.ok(estimate.buildings >= 1);
  assert.equal(estimate.preferred, null);
});

test('validates provider number, canonical road, Malaysian postcode and district independently of City', async (t) => {
  const attrs = { Addr_type: 'PointAddress', AddNum: '14', StAddr: '14 Jalan Desa Temiang 1',
    Postal: '70200', Country: 'MYS', City: 'Taman Kotamas', District: 'Taman Desa Temiang', Region: 'Negeri Sembilan' };
  const result = (attributes) => ({ attributes, location: { x: 101.9, y: 2.7 } });
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json({ candidates: [
    result({ ...attrs, StAddr: '14 Jalan Desa Temiang 2' }), result({ ...attrs, Postal: '43000' }),
    result({ ...attrs, District: 'Taman Other' }), result({ ...attrs, Addr_type: 'StreetAddress' }), result(attrs),
  ] }));
  const matches = await lookupStreetAddress('14', 'Jalan Desa Temiang 1', {
    postcode: '70200', locality: 'Taman Desa Temiang', city: 'Seremban', state: 'Negeri Sembilan',
  }, new AbortController().signal);
  assert.deepEqual(matches, [{ number: '14', point: [101.9, 2.7], source: 'provider' }]);
  assert.equal(fetch.mock.calls[0].arguments[0].searchParams.get('forStorage'), 'false');
});

test('street view candidates aim at each road-facing edge from its own street position', () => {
  const road = [xy(0), xy(78)];
  const estimate = doorEstimate({
    point: xy(30), paths: [road], buildings: [foot(26, 1), foot(36, -1)],
  }, '14', [ref(14, 30, 0, 'provider')]);
  assert.equal(estimate.streetTargets.length, 2);
  for (const candidate of estimate.streetTargets) {
    assert.deepEqual(candidate.frontagePath, road);
    assert.equal(candidate.roadPoint[1], 0);
    assert.equal(Math.abs(candidate.coordinates[1]), 5 / 111_320);
    assert.notEqual(candidate.coordinates[1], candidate.roadPoint[1]);
    assert.equal(candidate.footprint.properties.houseId, candidate.id);
  }
});

test('a nearby survey observation selects a street view without verifying the building or using its list position', () => {
  const candidate = { ...survey, entranceReferences: [], point: xy(28, -5), observed: '12' };
  const provider = [ref(12, 36, 0, 'provider')];
  const estimate = doorEstimate(candidate, '12', provider);
  assert.notEqual(estimate.suggestedFrontage.id, estimate.streetTargets[0].id);
  assert.deepEqual(estimate.suggestedFrontage.coordinates, xy(28, -5));
  assert.equal(estimate.preferred, null);
  assert.equal(estimate.suggestedFrontage.state, 'review');
  assert.equal(doorEstimate(candidate, '12', provider, [], { ambiguous: true }).suggestedFrontage, undefined);
  assert.equal(doorEstimate({ ...candidate, point: xy(28) }, '12', provider).suggestedFrontage, undefined);
  assert.equal(doorEstimate(candidate, '12', [ref(12, 36, 10, 'provider')]).suggestedFrontage, undefined);
});

test('a reviewed camera outlines the visible building on the correct side of the road', () => {
  const [lng, lat] = xy(36);
  const viewpoint = { point: { lng, lat }, heading: 180 };
  const target = reviewedDoorTarget(survey, viewpoint);
  assert.deepEqual(target.footprint.coordinates, [foot(36, -1)]);
  assert.ok(Math.abs(target.point.lat - xy(36, -5)[1]) < 1e-10);
  assert.equal(reviewedDoorTarget(survey, { ...viewpoint, point: { lng, lat: xy(36, -20)[1] } }), null);
});

test('a reviewed angle between two buildings leaves the building outline unresolved', () => {
  const [lng, lat] = xy(36);
  const candidate = { ...survey, buildings: [foot(33, -1), foot(39, -1)] };
  assert.equal(reviewedDoorTarget(candidate, { point: { lng, lat }, heading: 180 }), null);
});

test('directory clues in one polygon search at their own frontage rather than the center of the polygon', () => {
  const geometry = { center: { lng: 101, lat: 0 }, diagonal: 200 };
  const path = [xy(0), xy(60)];
  for (const east of [12, 30]) {
    const [lng, lat] = xy(east, 8);
    const point = { lng, lat };
    const request = streetPreviewSearch({ point, frontagePath: path }, geometry);
    assert.deepEqual(request.roadPoint, xy(east));
    assert.deepEqual(request.location, { lng, lat: 0 });
    assert.equal(request.frontagePath, path);
    assert.deepEqual(streetPreviewSearch({ point }, geometry), { location: point, radius: 25 });
  }
  const [lng, lat] = xy(20, 40);
  assert.equal(streetPreviewSearch({ point: { lng, lat }, frontagePath: path }, geometry), null);
  assert.deepEqual(streetPreviewSearch(null, geometry), { location: geometry.center, radius: 100 });
});

test('the street preview keeps the same area when the viewed house is inside it or on its frontage', () => {
  const [west, south] = xy(24, -20);
  const [east, north] = xy(46, -5);
  const area = { type: 'rectangle', bounds: [west, south, east, north] };
  const [lng, lat] = xy(36);
  assert.equal(streetPreviewArea(area, { point: { lng, lat } }), area);
  assert.equal(streetPreviewArea(area, { point: { lng, lat: xy(36, 40)[1] } }), null);
  assert.equal(streetPreviewArea(area, { point: { lng, lat: xy(36, 40)[1] },
    reviewedTarget: { point: { lng, lat: xy(36, -7)[1] } } }), area);
});

test('a selected frontage reuses the exact reviewed view and keeps the entrance pending', () => {
  const [lng, lat] = xy(36);
  const review = { literal: '14', viewpoint: { pano: 'verified-14', point: { lng, lat }, heading: 180 } };
  const fromStreet = { streetReview: review };
  const south = areaFeature({ type: 'rectangle', bounds: [xy(30)[0], xy(36, -20)[1], xy(42)[0], xy(36, -4)[1]] });
  const north = areaFeature({ type: 'rectangle', bounds: [xy(30)[0], xy(36, 4)[1], xy(42)[0], xy(36, 20)[1]] });
  const typed = savedDoorViewProof(survey, '14', fromStreet);
  const selected = savedDoorViewProof(survey, '14', fromStreet, south);
  assert.deepEqual(selected, typed);
  assert.ok(selected.estimated);
  assert.equal(selected.verified, undefined);
  assert.equal(savedDoorViewProof(survey, '14', fromStreet, north), null);
  const coverageOnly = { ...survey, buildings: [] };
  assert.equal(savedDoorViewProof(coverageOnly, '14', fromStreet, south).viewpoint, review.viewpoint);
  assert.equal(savedDoorViewProof(coverageOnly, '14', fromStreet, north), null);
  const facade = { literal: '18-J1', viewpoint: review.viewpoint, photos: [{ image: 'evidence' }] };
  const withPhoto = savedDoorViewProof(survey, '18', { facade }, south);
  assert.equal(withPhoto.facade, facade);
  assert.equal(withPhoto.viewpoint, facade.viewpoint);
  assert.equal(withPhoto.verified, undefined);
  assert.equal(savedDoorViewProof(survey, '18', { facade }, north), null);
});
