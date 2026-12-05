import assert from 'node:assert/strict';
import test from 'node:test';
import { mergeBoundaryLayers, savedForSelection, selectionConfirmations } from '../src/surveyBoundaryLayers.js';
import { containsPoint } from '../src/area.js';

function box(west, east, south = 0, north = 2) {
  return { type: 'Polygon', coordinates: [[[west, south], [east, south], [east, north], [west, north], [west, south]]] };
}

function home(id, order, west, east) {
  return { id, order, anchor: { lng: (west + east) / 2, lat: 1 }, geometry: box(west, east) };
}

const saved = { houses: Array.from({ length: 9 }, (_, i) => home('old-' + i, i + 1, i, i + 1)), gaps: [] };
const area = { selection: box(0, 9), start: { lat: 0.000000001, lng: 0 } };

test('closing or reopening the same selection can reuse the last archive, including a rounded start', () => {
  const preview = { input: area, saved };
  assert.equal(savedForSelection(preview, { ...area, requestId: 'closed' }), saved);
  assert.equal(savedForSelection(preview, { ...area, start: { lat: 0, lng: 0 } }), saved);
  assert.equal(savedForSelection(preview, { ...area, selection: box(0, 3) }), null);
  assert.equal(savedForSelection(preview, { ...area, start: { lat: 0, lng: 9 } }), null);
  assert.equal(savedForSelection(preview, null), null);
});

test('nine archived households survive the first tile, preliminary roofs and empty final evidence', () => {
  for (const interim of [[], [{ id: 'roof', geometry: box(0, 9), provisional: true }], [{ id: 'gap', geometry: box(0, 9), issue: 'uncertain_outline' }]]) {
    const merged = mergeBoundaryLayers(saved, interim, true);
    assert.deepEqual(merged.map(({ id, order, geometry }) => ({ id, order, geometry })),
      saved.houses.map(({ id, order, geometry }) => ({ id, order, geometry })));
    assert.ok(merged.every(item => item.historical));
  }
  assert.equal(mergeBoundaryLayers(saved, [], false).length, 9);
});

test('only witnessed gates replace archive entries, preserving neighbours and showing a candidate beyond the archive', () => {
  const actual = home('checked', 1, 3, 4);
  const roof = { id: 'roof', geometry: box(0, 12), provisional: true };
  const merged = mergeBoundaryLayers(saved, [actual, roof], true);
  assert.deepEqual(merged.filter(item => item.historical).map(item => item.order), [1, 2, 3, 5, 6, 7, 8, 9]);
  assert.equal(merged.find(item => item.id === actual.id).order, 4);
  const remainder = merged.find(item => item.id === 'roof');
  assert.ok(containsPoint([10, 1], remainder));
  assert.ok(!containsPoint([8.5, 1], remainder));
  assert.deepEqual(actual, home('checked', 1, 3, 4));
  assert.equal(mergeBoundaryLayers(saved, [actual], false).find(x => x.id === 'checked').order, 1);
});

test('new boundaries can merge or split archived gates; archived shapes never cross the new boundary', () => {
  const joined = home('joined', 1, 2.75, 5);
  const result = mergeBoundaryLayers(saved, [joined], true);
  assert.ok(!result.some(item => ['old-3','old-4'].includes(item.id)));
  const neighbour = result.find(item => item.id === 'old-2');
  assert.ok(containsPoint([2.5, 1], neighbour));
  assert.ok(!containsPoint([2.85, 1], neighbour));
  assert.equal(result.find(item => item.id === 'joined').order, null);
  const split = mergeBoundaryLayers(saved, [home('a', 1, 0, .4), home('b', 2, .4, 1)], false);
  assert.ok(!split.some(item => item.id === 'old-0'));
  assert.deepEqual(split.filter(item => !item.historical).map(item => item.id), ['a', 'b']);
});

test('archived gaps leave room for live candidates and the holes in their geometry', () => {
  const candidate = { id: 'roof', provisional: true, geometry: { type: 'Polygon', coordinates: [...box(0, 4).coordinates, ...box(1, 2, .5, 1.5).coordinates] } };
  const archive = { houses: [], gaps: [{ id: 'old-gap', issue: 'unresolved_row', geometry: box(0, 4) }] };
  const result = mergeBoundaryLayers(archive, [candidate], true);
  const oldGap = result.find(item => item.historical);
  assert.ok(containsPoint([1.5, 1], oldGap));
  assert.ok(!containsPoint([3, 1], oldGap));
});

test('a shared anchor on a new split never assigns the same archive ordinal twice', () => {
  const halves = [home('a', 1, 0, .5), home('b', 2, .5, 1)];
  const result = mergeBoundaryLayers(saved, halves, true);
  assert.deepEqual(result.filter(item => !item.historical).map(item => item.order), [null, null]);
});

test('a small overlap at an old edge pin keeps the surviving frame and a label inside it', () => {
  const corner = { ...home('corner', 1, 0, 10), anchor: { lng: 0.5, lat: 1 } };
  const newHouse = home('checked', 1, 0, 1);
  const result = mergeBoundaryLayers({ houses: [corner], gaps: [] }, [newHouse], false);
  const old = result.find(item => item.historical);
  assert.ok(old?.historical);
  assert.ok(containsPoint([old.anchor.lng, old.anchor.lat], old));
  assert.ok(!containsPoint([old.anchor.lng, old.anchor.lat], newHouse));
});

test('a finished census shows known plates once, even when its fresh reading is weaker or its order changed', () => {
  const archive = { houses: [home('template', 1, 5, 6)], gaps: [] };
  const prior = [home('proof', 9, 0, 1), home('outside', 2, 7, 8)].map(h => ({ ...h, kind: 'confirmed', plate: '29' }));
  const confirmations = selectionConfirmations(prior, box(0, 6), 'new-run');
  const live = { ...home('checked', 1, .01, 1.01), visiblePrefix: '2' };
  const merged = mergeBoundaryLayers(archive, [live], false, { settled: true, confirmations });
  assert.deepEqual(merged.map(h => [h.id, h.order, h.confirmedPlate, h.visiblePrefix]), [['checked', 1, '29', null]]);
  assert.equal(merged[0].savedConfirmation.id, 'known:proof');
  assert.equal(live.visiblePrefix, '2');
  const withdrawn = mergeBoundaryLayers(archive, [{ ...live, blockStoredPlate: true }], false, { settled: true, confirmations });
  assert.equal(withdrawn[0].confirmedPlate, undefined);
});

test('a stored number survives at its own location when a split or ambiguous join prevents assigning it', () => {
  const record = { ...home('saved', 1, 0, 2), historical: true, confirmedPlate: 'B44' };
  const split = [home('left', 1, 0, 1), home('right', 2, 1, 2)];
  const merged = mergeBoundaryLayers(null, split, false, { settled: true, confirmations: [record] });
  assert.deepEqual(merged.filter(item => item.confirmedPlate), [record]);
  const point = { id: 'registered', anchor: { lng: 1, lat: 1 }, confirmedPlate: 'B44' };
  assert.deepEqual(mergeBoundaryLayers(null, split, false, {settled:true, confirmations:[point]}).filter(h=>h.confirmedPlate), [point]);
});

test('a narrow frontage detection keeps the matched saved row inside the selection without importing its ordinals', () => {
  const gate = x => ({lng:x / 100000,lat:0.00001});
  const row = [0,1].map(i => ({id:'saved'+i,runId:'earlier', order:2-i, geometry:box(i/100000,(i+1)/100000,0,.0002),
    anchor:{lng:(i+.5)/100000,lat:.0001}, gatePoint:gate(i+.5)}));
  const current = row.map((h,i)=>({...h,id:'new'+i,order:i+1,geometry:box(i/100000,(i+1)/100000,0,.00006),
    anchor:{...h.anchor,lat:.00003}}));
  const selection = box(0,.00002,0,.00018);
  const options = {settled:true,layouts:[row],selection};
  const gap = {id:'old-gap',issue:'uncertain_outline',geometry:box(0,.00002,.00006,.00015)};
  const restored = mergeBoundaryLayers(null,[...current,gap],false,options);
  assert.deepEqual(restored.map(h=>[h.id,h.order,h.savedOutlineRun]),[['new0',1,'earlier'],['new1',2,'earlier']]);
  assert.ok(containsPoint([.000005,.00017],restored[0]));
  assert.ok(!containsPoint([.000005,.00019],restored[0]));
  const split = [{...row[0],gatePoint:gate(99)},row[1]];
  const unchanged=mergeBoundaryLayers(null,current,false,{...options,layouts:[split]});
  assert.deepEqual(unchanged,current);
});
