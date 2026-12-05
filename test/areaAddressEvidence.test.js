import assert from 'node:assert/strict';
import test from 'node:test';
import { areaFeature } from '../src/area.js';
import { areaDoorRows, currentAreaEntrances, displayedAreaFootprints, householdNumberEvidence, matchAreaEntrances, savedAreaDoorViews, surveyDoorViews, verifiedEntrancesInSelection } from '../src/areaAddressEvidence.js';

const point = (x, y = 0) => [101 + x / 111_320, 2 + y / 111_320];
const path = [point(0), point(60)];

test('a verified gate keeps its own number even if the same house had an earlier inference', () => {
  const slot = { status: 'inferred', number: '66' };
  assert.deepEqual(householdNumberEvidence({}, slot), { state: 'inferred', number: '66' });
  assert.deepEqual(householdNumberEvidence({ streetEntrance: {}, number: '68' }, slot), { state: 'confirmed', number: '68' });
  assert.deepEqual(householdNumberEvidence({}, slot, { number: '68' }), { state: 'confirmed', number: '68' });
  assert.deepEqual(householdNumberEvidence({ streetEntrance: {}, number: '68' }, { status: 'verified', number: '70' }), { state: 'review' });
});

test('after refreshing a selection the map uses the current street inventory for inferred numbers', () => {
  const street = 'Jalan Desa Temiang 3';
  const selection = areaFeature({ type: 'rectangle', bounds: [...point(0), ...point(40,20)] });
  const [lng,lat] = point(25,10);
  const report = { street, doors: [{ status: 'inferred', number: '66', neighbors: ['64','68'], point: {lng,lat} }] };
  assert.equal(surveyDoorViews(report, selection).length, 1);
  assert.deepEqual(surveyDoorViews(report, selection, { streets: [street], households: [] }), []);
  assert.equal(surveyDoorViews(report, selection, { street: 'Jalan Desa Temiang 4', households: [] }).length, 1);
});

test('a reading audited as unlocated has photo links but no stale map clue for the same street', () => {
  const street = 'Jalan Desa Temiang 3';
  const other = 'Jalan Desa Temiang 4';
  const selection = areaFeature({ type: 'rectangle', bounds: [...point(0), ...point(40,20)] });
  const [lng, lat] = point(25,10);
  const doors = [{ status: 'read', number: '62', displayPoint: { lng, lat } }];
  const inventory = { streets: [street, other], unlocatedReadings: [{ street, number: '62' }] };
  assert.deepEqual(surveyDoorViews({ street, doors }, selection, inventory), []);
  assert.deepEqual(surveyDoorViews({ street, doors, unlocatedReadings: inventory.unlocatedReadings }, selection), []);
  assert.equal(surveyDoorViews({ street: other, doors }, selection, inventory).length, 1);
});

test('an entrance on Jalan 6 with survey geometry on Jalan 11 survives a map reload', () => {
  const street = 'Jalan Desa Temiang 6';
  const surveyStreet = 'Jalan Desa Temiang 11';
  const selection = areaFeature({ type: 'rectangle', bounds: [...point(0), ...point(40,20)] });
  const [lng,lat] = point(9,8);
  const records = verifiedEntrancesInSelection([{ id: 'gate', street, surveyStreet, houseNumber: '8', entrance: {lng,lat} }], selection);
  assert.equal(currentAreaEntrances([], records, surveyStreet, selection)[0].street, street);
  assert.deepEqual(currentAreaEntrances([], records, 'Jalan Desa Temiang 4', selection), []);
});

test('a refreshed registry removes a withdrawn gate from the earlier survey snapshot', () => {
  const street = 'Jalan Desa Temiang 3';
  const selection = areaFeature({ type: 'rectangle', bounds: [...point(0), ...point(40,20)] });
  const oldGate = { addressId: 'gate-68', street, number: '68', source: 'verified', point: point(18,8) };
  assert.deepEqual(currentAreaEntrances([oldGate], [], street, selection, { registryIsCurrent: true }), []);
  assert.deepEqual(currentAreaEntrances([oldGate], [], street, selection), [oldGate]);
});

test('an in-area single-photo read displays the literal without claiming a verified entrance', () => {
  const selection = areaFeature({ type: 'rectangle', bounds: [...point(0), ...point(40, 20)] });
  const [lng, lat] = point(14, 8);
  const reading = { number: '24', status: 'read', literal: '24-J2', cameras: 1, displayPoint: { lng, lat }, viewpoint: { pano: 'first' } };
  const [view] = surveyDoorViews({ jobId: 'survey', street: 'Jalan Desa Temiang 2', doors: [reading] }, selection);
  assert.equal(view.observedLiteral, '24-J2');
  assert.equal(view.cameras, 1);
  assert.equal(view.verified, false);
  assert.equal(view.point, undefined);
  assert.deepEqual(view.displayPoint, { lng, lat });
  assert.equal(surveyDoorViews({ doors: [{ ...reading, status: 'conflict' }] }, selection).length, 0);
});
const roof = (id, x, linked = true) => ({
  geometry: { type: 'Polygon', coordinates: [[point(x - 3, 12), point(x + 3, 12), point(x + 3, 24), point(x - 3, 24), point(x - 3, 12)]] },
  properties: { houseId: id, linked },
});

test('connects an independently located entrance to the unique measured house behind it', () => {
  const entry = { number: '14', point: point(19, 6) };
  const result = matchAreaEntrances([entry], [roof('next', 27), roof('target', 19)], path, [{ id: 'target' }, { id: 'next' }]);
  assert.deepEqual(result, new Map([['target', entry]]));
});

test('does not assign an entrance if the mapped roof is shared or already assigned to another number', () => {
  const entry = { number: '14', point: point(19, 6) };
  const house = { id: 'target', number: '16' };
  assert.equal(matchAreaEntrances([entry], [roof('target', 19)], path, [house]).size, 0);
  assert.equal(matchAreaEntrances([entry], [roof('target', 19), roof('other', 19)], path,
    [{ id: 'target' }, { id: 'other' }]).size, 0);
});

test('readable door evidence appears once even when candidate roofs are unresolved', () => {
  const houses = [
    { house: { id: 'one' }, state: 'empty' },
    { house: { id: 'two' }, state: 'inferred', number: '16' },
    { house: { id: 'three' }, state: 'empty' },
  ];
  const views = ['18', '16', '14'].map((houseNumber) => ({ houseNumber, viewpoint: { pano: houseNumber } }));
  const result = areaDoorRows(houses, [...views, views[1]]);
  assert.deepEqual(result.rows.map(({ number }) => number), ['14', '16', '18']);
  assert.equal(result.rows[1].view, views[1]);
  assert.deepEqual(result.candidates, houses);
  assert.equal(result.located.size, 0);
});

test('an established entrance takes precedence and other rows retain their position without street evidence', () => {
  const saved = { house: { id: 'located' }, state: 'confirmed', number: '18' };
  const pending = { house: { id: 'unmapped' }, state: 'empty' };
  const houses = [saved, pending];
  assert.equal(areaDoorRows(houses, [{ houseNumber: '18' }]).rows, houses);
  const result = areaDoorRows(houses, [{ houseNumber: '18' }, { houseNumber: '16' }]);
  assert.deepEqual(result.rows.map(({ number }) => number), ['16', '18']);
  assert.equal(result.rows[1], saved);
  assert.deepEqual(result.candidates, [pending]);
  assert.deepEqual([...result.located], ['18']);
});

test('redrawing retains a verified entrance with no unique roof and suppresses duplicate clues', () => {
  const [[west, south], [east, north]] = [point(0, 0), point(60, 40)];
  const selection = areaFeature({ type: 'rectangle', bounds: [west, south, east, north] });
  const gate = point(19, 6);
  const saved = savedAreaDoorViews([
    { number: '16', point: gate, source: 'verified' },
    { number: '18', point: point(19, -1), source: 'verified' },
    { number: '20', point: point(25, 7), source: 'facade' },
  ], selection, 'Jalan Contoh 1');
  const linked = { house: { id: 'located' }, state: 'confirmed', number: '14' };
  const unlinked = { house: { id: 'guess' }, state: 'inferred', number: '16' };
  const rows = areaDoorRows([linked, unlinked], [...saved, { houseNumber: '16' }]);

  assert.deepEqual(rows.rows.map(({ number }) => number), ['14', '16']);
  assert.deepEqual(rows.rows[1].view.point, { lng: gate[0], lat: gate[1] });
  assert.equal(rows.rows[1].view.verified, true);
  assert.deepEqual([...rows.located], ['14', '16']);
  assert.equal(rows.streetNumbers.size, 0);
  assert.deepEqual(rows.candidates, [unlinked]);
});

test('default outlines omit unassigned survey roofs and keep one outline per house', () => {
  const measured = roof('measured', 19);
  const estimated = { ...measured, properties: { ...measured.properties, estimated: true } };
  const fitted = { ...roof('fitted', 27), properties: { houseId: 'fitted', linked: true, estimated: true } };
  const survey = roof('survey', 35, false);
  const layer = { type: 'FeatureCollection', features: [estimated, fitted, survey, measured] };

  assert.deepEqual(displayedAreaFootprints(layer, []).features, [measured, fitted]);
  assert.equal(layer.features.length, 4);
});

test('confirmed gates and complete saved roofs replace survey candidates within a selection', () => {
  const [[west, south], [east, north]] = [point(0, 0), point(60, 20)];
  const selection = areaFeature({ type: 'rectangle', bounds: [west, south, east, north] });
  const partial = roof('partial', 19);
  const duplicate = roof('wrong-number', 27);
  const records = ['14', '16', '18'].map((number, index) => ({
    number, source: 'verified', point: point(19 + index * 8, 6), footprint: roof(number, 19 + index * 8).geometry,
  }));
  const addressRows = [
    { house: { id: 'partial' }, number: '14', state: 'confirmed' },
    { house: { id: 'wrong-number', roofAnchor: point(27, 16) }, number: '20', state: 'inferred' },
  ];
  const views = savedAreaDoorViews(records, selection, 'Jalan Contoh 1');
  const { rows, candidates, covered } = areaDoorRows(addressRows, [{ houseNumber: '16' }, ...views]);
  const savedRoofs = new Map(rows.map(({ number, view }) => [`saved:${number}`, view]));
  const layer = { type: 'FeatureCollection', features: [partial, duplicate] };

  assert.deepEqual(rows.map(({ number }) => number), ['14', '16', '18']);
  assert.deepEqual(candidates, addressRows);
  assert.deepEqual(displayedAreaFootprints(layer, candidates, savedRoofs).features.map(({ geometry }) => geometry),
    records.map(({ footprint }) => footprint));
  assert.deepEqual(rows[0].view.point, { lng: records[0].point[0], lat: records[0].point[1] });

  const unlinkedRoof = { ...roof('unlinked', 19, false), properties: { houseId: 'unlinked', linked: false, anchor: point(19, 15) } };
  const neighbor = roof('neighbor', 47, false);
  const reviewLayer = { ...layer, features: [...layer.features, unlinkedRoof, neighbor] };
  assert.deepEqual(displayedAreaFootprints(reviewLayer, candidates, savedRoofs, { showCandidates: true, covered })
    .features.map(({ geometry }) => geometry), [neighbor.geometry, ...records.map(({ footprint }) => footprint)]);
});

test('a successful correction supersedes a stale area response on the same street', () => {
  const [[west, south], [east, north]] = [point(0, 0), point(60, 40)];
  const selection = areaFeature({ type: 'rectangle', bounds: [west, south, east, north] });
  const footprint = roof('14', 19).geometry;
  const old = { number: '14', source: 'verified', point: point(19, 12), footprint };
  const neighbor = { number: '16', source: 'verified', point: point(27, 8) };
  const viewpoint = { point: { lng: point(25, 0)[0], lat: point(25, 0)[1] }, heading: 315, pitch: -9, zoom: 1.2 };
  const record = { ...old, street: 'Jln. Contoh 1', point: point(19, 14), viewpoint };
  const snapshot = [old, neighbor];
  const refreshed = currentAreaEntrances(snapshot, [record], 'Jalan Contoh 1', selection);
  const views = savedAreaDoorViews(refreshed, selection, 'Jalan Contoh 1');
  const target = views.find(({ houseNumber }) => houseNumber === '14');

  assert.deepEqual(refreshed, [neighbor, record]);
  assert.deepEqual(target.point, { lng: record.point[0], lat: record.point[1] });
  assert.equal(target.footprint, footprint);
  assert.equal(target.viewpoint, viewpoint);
  assert.equal(currentAreaEntrances(snapshot, [record], 'Jalan Contoh 2', selection), snapshot);
});

test('a matching number on an unrelated survey roof remains visible in review details', () => {
  const neighbor = roof('candidate', 35);
  const candidate = { house: { id: 'candidate', roofAnchor: point(35, 16) }, number: '14', state: 'directory' };
  const saved = { houseNumber: '14', verified: true, footprint: roof('14', 19).geometry };
  const { candidates, covered } = areaDoorRows([candidate], [saved]);
  const layer = { type: 'FeatureCollection', features: [neighbor] };
  const savedRoofs = new Map([['saved:14', saved]]);

  assert.deepEqual(candidates, [candidate]);
  assert.deepEqual(displayedAreaFootprints(layer, candidates, savedRoofs, { showCandidates: true, covered })
    .features.map(({ geometry }) => geometry), [neighbor.geometry, saved.footprint]);
});

test('a narrow selection with no named frontage restores verified entries by gate and keeps different addresses', () => {
  const [[west, south], [east, north]] = [point(0, 0), point(8.9, 8.9)];
  const selection = areaFeature({ type: 'rectangle', bounds: [west, south, east, north] });
  const records = [2, 6, 15].map((offset, index) => {
    const [lng, lat] = point(offset, 4);
    return { id: `id-${index}`, street: `Jalan Contoh ${index}`, houseNumber: '14', entrance: { lng, lat },
      footprint: roof(`id-${index}`, offset).geometry, viewpoint: { point: { lng, lat }, heading: 180 } };
  });
  const entries = verifiedEntrancesInSelection(records, selection);
  const views = savedAreaDoorViews(entries, selection);
  const { rows, located } = areaDoorRows([], views, true);

  assert.deepEqual(rows.map(({ view }) => view.addressId), ['id-0', 'id-1']);
  assert.deepEqual(rows.map(({ view }) => view.street), ['Jalan Contoh 0', 'Jalan Contoh 1']);
  assert.equal(located.size, 2);
  assert.equal(rows[1].view.viewpoint, records[1].viewpoint);
  assert.equal(rows[1].view.footprint, records[1].footprint);
});

test('adding a saved roof to a linked door keeps other unresolved households in the list', () => {
  const matched = { house: { id: 'matched' }, number: '14', state: 'confirmed' };
  const unknown = { house: { id: 'next', roofAnchor: point(35, 16) }, state: 'empty' };
  const view = { houseNumber: '14', verified: true, footprint: roof('14', 19).geometry };
  const { rows, candidates } = areaDoorRows([unknown, matched], [view]);

  assert.deepEqual(rows, [{ number: '14', view }, unknown]);
  assert.deepEqual(candidates, [matched]);
});

test('street evidence without a house match leaves candidate outlines in the details', () => {
  const layer = { type: 'FeatureCollection', features: [roof('candidate', 19)] };
  const { candidates } = areaDoorRows([{ house: { id: 'candidate' }, state: 'empty' }], [{ houseNumber: '14' }]);
  assert.equal(displayedAreaFootprints(layer, candidates), null);
});
