import assert from 'node:assert/strict';
import test from 'node:test';
import { areaFeature } from '../src/area.js';
import { canKeepRowFit, candidateOutlineId, conflictsWithEstablishedFrontage, findEntranceMatch, hasNumberEvidence, houseFootprintLayer, insideDifferentRoof, mappedOutlineFor, matchEditedOutlines, matchesReviewedPositions, reconcileCandidates, removalForHouse } from '../src/houseCandidates.js';

const selection = areaFeature({ type: 'rectangle', bounds: [-.0002, -.0002, .0003, .0003] });

function outline(id, west, east, anchorX, estimated = false) {
  const { geometry } = areaFeature({ type: 'rectangle', bounds: [west, -.00005, east, .00012] });
  return { id, geometry, anchor: [anchorX, .00004], estimated };
}

function entrance(id, number, lng) {
  const coordinates = [lng, 0];
  return { id, number, coordinates, streetEntrance: { coordinates } };
}

test('position review follows household IDs and ignores numerical roundoff', () => {
  const reviewed = new Map([['first', [101.934, 2.7607]], ['second', [101.9341, 2.7606]]]);
  const refreshed = [{ id: 'second', coordinates: [101.93410000000002, 2.7606] },
    { id: 'first', coordinates: [101.93399999999998, 2.760700000000001] }];
  assert.equal(matchesReviewedPositions(refreshed, reviewed), true);
  assert.equal(matchesReviewedPositions(refreshed.slice(0, 1), reviewed), false);
  assert.equal(matchesReviewedPositions([{ ...refreshed[0], id: 'third' }, refreshed[1]], reviewed), false);
  assert.equal(matchesReviewedPositions([{ ...refreshed[0], coordinates: [101.93411, 2.7606] }, refreshed[1]], reviewed), false);
});

test('a widened fit preserves unchanged estimated house IDs without following reused slots', () => {
  const initial = [
    { id: 'old-middle', coordinates: [.000025, 0], estimated: true },
    { id: 'old-end', coordinates: [.000075, 0], estimated: true },
  ];
  const initialOutlines = [outline('old-middle', 0, .00005, .000025, true), outline('old-end', .00005, .0001, .000075, true)];
  const previous = reconcileCandidates([], initial, initialOutlines, selection);
  const widened = [
    { id: 'old-middle', coordinates: [-.000025, 0], estimated: true },
    { id: 'middle', coordinates: [.000025000001, 0], estimated: true },
    { id: 'old-end', coordinates: [.000082, 0], estimated: true },
  ];
  const widenedOutlines = [outline('old-middle', -.00005, 0, -.000025, true), outline('middle', 0, .00005, .000025, true),
    outline('old-end', .00005, .00012, .000082, true)];
  const homes = reconcileCandidates(previous, widened, widenedOutlines, selection);
  assert.deepEqual(homes.map(candidateOutlineId), widened.map(({ id }) => id));
  assert.equal(homes[1].id, 'old-middle');
  assert.deepEqual(homes[1].coordinates, widened[1].coordinates);
  assert.equal(homes[1].estimate, widenedOutlines[1]);
  assert.notEqual(homes[0].id, 'old-middle');
  assert.notEqual(homes[2].id, 'old-end');
  assert.equal(new Set(homes.map(({ id }) => id)).size, 3);

  const contested = [widened[1], { ...widened[1], id: 'second-claim' }];
  assert.ok(reconcileCandidates(previous, contested, widenedOutlines, selection).every(({ id }) => id !== 'old-middle'));
});

test('a provisional home keeps its ID when measured roof evidence appears and refreshes', () => {
  const coordinates = [.000025, 0];
  const provisional = { id: 'provisional', coordinates, estimated: true };
  const estimated = outline(provisional.id, 0, .00005, .000025, true);
  const previous = reconcileCandidates([], [provisional], [estimated], selection);
  const roof = outline('roof', 0, .00005, .000025);
  const fitted = { ...estimated, id: roof.id, sourceIds: [roof.id] };
  const sourced = { id: roof.id, coordinates, estimated: true, sourceIds: [roof.id], sourceRoof: roof };
  const [revealed] = reconcileCandidates(previous, [sourced], [fitted], selection);
  assert.equal(revealed.id, provisional.id);
  assert.equal(candidateOutlineId(revealed), roof.id);
  assert.equal(mappedOutlineFor(revealed), roof.id);
  assert.equal(revealed.sourceRoof, roof);

  const measured = { id: roof.id, coordinates: [.000024, .00001] };
  const [refreshed] = reconcileCandidates([revealed], [measured], [roof], selection);
  assert.equal(refreshed.id, provisional.id);
  assert.equal(candidateOutlineId(refreshed), roof.id);
  assert.equal(refreshed.mappedRoof, roof);
  assert.deepEqual(refreshed.coordinates, measured.coordinates);
});

test('clipping a setback roof keeps the same door and its measured source through refitting', () => {
  const coordinates = [.000025, 0];
  const roof = outline('setback', 0, .00005, .000025);
  const provisional = { id: 'fitted', coordinates, estimated: true };
  const estimate = outline(provisional.id, 0, .00005, .000025, true);
  const measured = { id: roof.id, coordinates, estimated: true, sourceIds: [roof.id], sourceRoof: roof, roofAnchor: roof.anchor };
  const fitted = { ...estimate, id: roof.id, sourceIds: [roof.id] };
  const initial = reconcileCandidates([], [measured], [fitted], selection);

  const [clipped] = reconcileCandidates(initial, [provisional], [estimate], selection);
  assert.equal(clipped.id, roof.id);
  assert.equal(candidateOutlineId(clipped), provisional.id);
  assert.equal(mappedOutlineFor(clipped), roof.id);
  assert.equal(clipped.sourceRoof, roof);
  assert.deepEqual(clipped.roofAnchor, roof.anchor);
  const [restored] = reconcileCandidates([clipped], [measured], [fitted], selection);
  assert.equal(restored.id, roof.id);
  assert.equal(candidateOutlineId(restored), roof.id);

  const different = { id: 'independent-roof', coordinates };
  const [other] = reconcileCandidates(initial, [different], [outline(different.id, 0, .00005, .000025)], selection);
  assert.equal(other.id, different.id);
  assert.equal(other.sourceRoof, undefined);

  const shifted = { ...measured, coordinates: [.000032, 0] };
  const split = reconcileCandidates(initial, [shifted, provisional], [fitted, estimate], selection);
  assert.deepEqual(split.map(({ id }) => id), [roof.id, provisional.id]);
});

test('fallback roof centers do not move established doors into a crop', () => {
  const roof = outline('measured', 0, .00005, .000025);
  const coordinates = [.000025, 0];
  const roadPoint = [.000025, -.00005];
  const candidate = { id: roof.id, coordinates, roadPoint, roofRoadPoint: roadPoint, roofAnchor: roof.anchor };
  const crop = areaFeature({ type: 'rectangle', bounds: [0, .00001, .00004, .00009] });
  const previous = reconcileCandidates([], [candidate], [roof], selection);
  const fallback = { id: roof.id, coordinates: roof.anchor, roofAnchor: roof.anchor };
  const [after] = reconcileCandidates(previous, [fallback], [roof], crop);
  assert.equal(after.id, roof.id);
  assert.deepEqual(after.coordinates, coordinates);
  assert.deepEqual(after.roofRoadPoint, roadPoint);
  const [reopened] = reconcileCandidates([after], [candidate], [roof], selection);
  assert.equal(reopened.id, after.id);
  assert.deepEqual(reopened.coordinates, coordinates);
});

test('a freshly corroborated measured roof retains its door alongside new fallback candidates', () => {
  const roof = { ...outline('measured', 0, .00005, .000025), verificationOnly: true };
  const coordinates = [.000025, 0];
  const prior = { id: roof.id, outlineId: 'old-fit', mappedOutlineId: roof.id, coordinates,
    estimated: true, sourceRoof: roof, roofAnchor: roof.anchor, roofRoadPoint: [.000025, -.00005] };
  const newcomer = outline('new', .000085, .00013, .000105);
  const candidates = [{ id: newcomer.id, coordinates: newcomer.anchor }];
  const footprints = [roof, newcomer];
  const houses = reconcileCandidates([prior], candidates, footprints, selection);
  assert.deepEqual(houses.map(({ id, coordinates }) => [id, coordinates]), [[roof.id, coordinates], [newcomer.id, newcomer.anchor]]);
  const layer = houseFootprintLayer(footprints, houses, matchEditedOutlines(footprints, new Set([newcomer.id]), []), selection, prior.id);
  assert.deepEqual(layer.features.map(({ id, properties }) => [id, properties.houseId, properties.linked, properties.active]),
    [[roof.id, prior.id, true, true], [newcomer.id, newcomer.id, true, false]]);
});

test('a conflicting parallel road does not relocate or drop established measured doors', () => {
  const front = { status: 'matched', name: 'Front Street', path: [[-.0001, -.00006], [.0003, -.00006]] };
  const rear = { status: 'matched', name: 'Rear Street', path: [[-.0001, .00017], [.0003, .00017]] };
  const roofs = [outline('first', 0, .00005, .000025), outline('second', .00005, .0001, .000075)];
  const previousPins = roofs.map(({ id, anchor: [x, y] }) => ({
    id, coordinates: [x, 0], roofAnchor: [x, y], roofRoadPoint: [x, -.00006], roadPoint: [x, -.00006],
  }));
  const previous = reconcileCandidates([], previousPins, roofs, selection, [], undefined, undefined, front.path);
  const newRoof = outline('new', .00015, .0002, .000175);
  const shifted = { ...previousPins[1], coordinates: [.000075, .00012], roadPoint: [.000075, .00017] };
  const newHouse = { id: newRoof.id, coordinates: [.000175, .00012], roadPoint: [.000175, .00017] };
  const candidates = [shifted, newHouse];
  const footprints = [...roofs, newRoof];
  const before = { candidates: previousPins, footprints: roofs, frontage: front };
  const after = { candidates, footprints, frontage: rear };
  assert.equal(conflictsWithEstablishedFrontage(before, after, selection), true);
  assert.equal(conflictsWithEstablishedFrontage(before, { ...after, frontage: front }, selection), false);
  assert.equal(conflictsWithEstablishedFrontage(before, { ...after, footprints: [newRoof] }, selection), false);
  const narrow = areaFeature({ type: 'rectangle', bounds: [.00008, -.00002, .0002, .00014] });
  const actualGate = [.00009, 0];
  const saved = { ...previous[1], streetEntrance: { coordinates: actualGate }, gateFrontagePath: front.path };
  assert.equal(conflictsWithEstablishedFrontage(before, after, narrow), false);
  assert.equal(conflictsWithEstablishedFrontage(before, after, narrow, [saved]), true);
  const autoOnly = areaFeature({ type: 'rectangle', bounds: [.00007, -.00002, .00008, .00014] });
  assert.equal(conflictsWithEstablishedFrontage(before, after, autoOnly, [saved]), false);
  const widened = reconcileCandidates(previous, candidates, footprints, selection, [], undefined, undefined, rear.path);
  assert.deepEqual(widened.map(({ id, coordinates }) => [id, coordinates]), [
    ...previousPins.map(({ id, coordinates }) => [id, coordinates]), [newHouse.id, newHouse.coordinates],
  ]);
});

test('a reversed roof fit retains both its measured doors and corroborated provisional cells', () => {
  const front = { status: 'matched', name: 'Front Street', path: [[-.0001, -.00006], [.0003, -.00006]] };
  const rear = { status: 'matched', name: 'Rear Street', path: [[-.0001, .00017], [.0003, .00017]] };
  const frontRoof = outline('front', 0, .00005, .000025);
  const rearRoof = outline('rear', 0, .00005, .000025);
  const fittedFront = { ...frontRoof, estimated: true, sourceIds: ['front', 'rear'] };
  const fittedRear = { ...rearRoof, estimated: true, sourceIds: ['rear', 'front'] };
  const gap = outline('front-gap', .00005, .0001, .000075, true);
  const refittedGap = { ...gap, id: 'rear-gap' };
  const frontDoor = { id: frontRoof.id, estimated: true, coordinates: [.000025, 0], sourceRoof: frontRoof,
    sourceIds: fittedFront.sourceIds, roofRoadPoint: [.000025, -.00006], roadPoint: [.000025, -.00006] };
  const before = { frontage: front, footprints: [fittedFront, gap],
    candidates: [frontDoor, { id: gap.id, estimated: true, coordinates: [.000075, 0] }] };
  const after = { frontage: rear, footprints: [fittedRear, refittedGap],
    candidates: [
      { id: rearRoof.id, estimated: true, coordinates: [.000025, .0001], sourceIds: fittedRear.sourceIds, sourceRoof: rearRoof },
      { id: refittedGap.id, estimated: true, coordinates: [.000075, .0001] },
    ] };
  const previous = reconcileCandidates([], before.candidates, before.footprints, selection);
  assert.equal(conflictsWithEstablishedFrontage(before, after, selection, previous), true);
  const kept = reconcileCandidates(previous, after.candidates, after.footprints, selection, [], undefined, undefined,
    null, { incomingFrontage: rear.path });
  assert.deepEqual(kept.map(({ id, coordinates }) => [id, coordinates]), previous.map(({ id, coordinates }) => [id, coordinates]));
  assert.deepEqual(kept.map(candidateOutlineId), [rearRoof.id, refittedGap.id]);
});

test('a numbered or moved household claims its new cell along a known measured roof approach', () => {
  const point = (x, y) => [x / 111_320, y / 111_320];
  const shape = (id, left, bottom, right, top, estimated = false) => ({
    id, estimated, anchor: point((left + right) / 2, (bottom + top) / 2),
    ...areaFeature({ type: 'rectangle', bounds: [...point(left, bottom), ...point(right, top)] }),
  });
  const roof = shape('setback', 0, 6, 6, 16);
  const prior = { id: roof.id, coordinates: point(3, .4), estimated: true, number: '58',
    sourceIds: [roof.id], sourceRoof: roof, roofAnchor: roof.anchor, roofRoadPoint: point(3, -6),
    estimate: shape(roof.id, 0, .4, 6, 15, true) };
  const replacement = shape('refit', 0, .8, 6, 5, true);
  const adjoining = shape('neighbor', 6, .8, 12, 5, true);
  const candidates = [replacement, adjoining].map(({ id }) => ({
    id, coordinates: point(id === replacement.id ? 3 : 9, .8), estimated: true,
  }));
  const outlines = [replacement, adjoining];
  for (const home of [prior, { ...prior, manual: true, coordinates: point(3, -1.5) }]) {
    const [verified, neighbor] = reconcileCandidates([home], candidates, outlines, selection);
    assert.equal(verified.id, home.id);
    assert.equal(verified.number, home.number);
    assert.deepEqual(verified.coordinates, home.coordinates);
    assert.equal(candidateOutlineId(verified), replacement.id);
    assert.equal(neighbor.id, adjoining.id);
    const removal = removalForHouse(home);
    assert.deepEqual(reconcileCandidates([], candidates, outlines, selection, [removal]).map(({ id }) => id), [adjoining.id]);
  }
});

test('retains a row fit through an empty expansion on the same physical road', () => {
  const frontage = { status: 'matched', name: 'Jalan Desa Temiang 3', path: [[0, 0], [.001, 0]] };
  const front = { id: 'front', estimated: true, sourceIds: ['front', 'rear'], coordinates: [.0002, .00008], roadPoint: [.0002, 0] };
  const gap = { id: 'gap', estimated: true, coordinates: [.00025, .00008], roadPoint: [.00025, 0] };
  const other = { id: 'other', coordinates: [.0003, .00008], roadPoint: [.0003, 0] };
  const previous = {
    frontage, footprints: [front, gap, other], candidates: [front, gap, other],
  };
  const refreshed = {
    frontage: { ...frontage, path: [[-.0001, 0], [.0012, 0]] },
    candidates: [{ id: 'front' }, { id: 'rear' }], footprints: [{ id: 'front' }, { id: 'rear' }],
  };
  assert.equal(canKeepRowFit(previous, refreshed, selection), true);
  assert.equal(canKeepRowFit(previous, { ...refreshed, frontage: { ...frontage, path: [[0, .0001], [.001, .0001]] } }, selection), false);
  assert.equal(canKeepRowFit(previous, { ...refreshed, footprints: [...refreshed.footprints, { id: 'new' }] }, selection), false);
  assert.equal(canKeepRowFit(previous, { ...refreshed, candidates: [{ id: 'front' }, { id: 'new' }] }, selection), false);
  const clipped = areaFeature({ type: 'rectangle', bounds: [.000225, .00001, .00035, .0004] });
  assert.equal(canKeepRowFit(previous, { ...refreshed, candidates: [other], footprints: [other] }, clipped), true);
  assert.equal(canKeepRowFit(previous, { ...refreshed, candidates: [front], footprints: [front] }, clipped), false);
  const missedFrontage = { frontage: { status: 'none' }, candidates: [], footprints: [other] };
  assert.equal(canKeepRowFit(previous, missedFrontage, clipped), true);
  assert.equal(canKeepRowFit(previous, { ...missedFrontage, footprints: [{ id: 'clipped', verificationOnly: true }] }, clipped), true);
  assert.equal(canKeepRowFit(previous, { ...missedFrontage, frontage: { status: 'unavailable' } }, clipped), true);
  const rooftopFallback = { ...refreshed, frontage: { status: 'unavailable' }, candidates: [...refreshed.candidates, other] };
  assert.equal(canKeepRowFit(previous, rooftopFallback, selection), true);
  assert.equal(canKeepRowFit(previous, { ...rooftopFallback, frontage }, selection), false);
  assert.equal(canKeepRowFit(previous, { ...missedFrontage, footprints: [{ id: 'new' }] }, clipped), false);
  assert.equal(canKeepRowFit(previous, { ...missedFrontage, frontage: { status: 'ambiguous' }, footprints: [] }, clipped), false);
  const ambiguous = { ...missedFrontage, frontage: { status: 'ambiguous' }, footprints: [{ ...other, verificationOnly: true }] };
  assert.equal(canKeepRowFit(previous, ambiguous, clipped, true), true);
  assert.equal(canKeepRowFit(previous, { ...ambiguous, footprints: [{ id: 'new', verificationOnly: true }] }, clipped, true), false);
  const rear = { ...missedFrontage, frontage: { ...frontage, name: 'Rear Lane', path: [[0, .0002], [.001, .0002]] } };
  assert.equal(canKeepRowFit(previous, rear, clipped, true), true);
  assert.equal(canKeepRowFit(previous, rear, clipped), true);
  assert.equal(canKeepRowFit(previous, { ...rear, footprints: [] }, clipped), false);
  assert.equal(canKeepRowFit(previous, { ...rear, footprints: [other, { id: 'new', verificationOnly: true }] }, clipped), false);
  assert.equal(canKeepRowFit(previous, { ...rear, candidates: [gap, other] }, clipped, true), true);
});

test('a verified boundary entrance returns to its original mapped roof after a temporary estimate', () => {
  const gate = entrance('roof-a', '58', .00005);
  const estimated = [{ id: 'temporary-estimate', coordinates: [.00003, 0], estimated: true }];
  const interim = reconcileCandidates([gate], estimated, [outline('temporary-estimate', 0, .0001, .00003, true)],
    selection);
  assert.equal(interim.length, 1);
  assert.equal(candidateOutlineId(interim[0]), 'temporary-estimate');
  assert.equal(interim[0].mappedOutlineId, 'roof-a');

  const mapped = [{ id: 'roof-a', coordinates: [.00002, 0] }, { id: 'roof-b', coordinates: [.00009, 0] }];
  const footprints = [outline('roof-a', 0, .00005, .00002), outline('roof-b', .00005, .0001, .000052)];
  const restored = reconcileCandidates(interim, mapped, footprints, selection);
  assert.deepEqual(restored.map((home) => [candidateOutlineId(home), home.number]), [
    ['roof-a', '58'], ['roof-b', undefined],
  ]);
});

test('an estimate spanning two verified entrances cannot add a third household', () => {
  const doors = [entrance('roof-a', '58', .000025), entrance('roof-b', '60', .000075)];
  const estimate = { id: 'shared-estimate', coordinates: [.00005, 0], estimated: true };
  const result = reconcileCandidates(doors, [estimate], [outline(estimate.id, 0, .0001, .00005, true)], selection);
  assert.deepEqual(result, doors);
});

test('a verified manually added gate without any roof can be corrected nearby on the same side', () => {
  const point = (east, north) => [101.934 + east / 111_320, 2.7606 + north / 111_320];
  const path = [point(-5, 0), point(20, 0)];
  const coordinates = point(5, .7);
  const house = { id: 'manual', coordinates, manual: true, added: true, streetEntrance: { coordinates }, gateFrontagePath: path };
  assert.equal(findEntranceMatch([], [], house, null, point(6.5, .7)), undefined);
  assert.equal(findEntranceMatch([], [], house, null, point(7.2, .7)), null);
  assert.equal(findEntranceMatch([], [], house, null, point(5, -.7)), null);
  assert.equal(findEntranceMatch([], [], { ...house, manual: false, added: false }, null, point(6.5, .7)), null);
});

test('a temporary estimate keeps an unedited mapped neighbor separate during restoration and removal', () => {
  const mapped = [{ id: 'roof-a', coordinates: [.000025, 0] }, { id: 'roof-b', coordinates: [.000075, 0] }];
  const roofs = [outline('roof-a', 0, .00005, .000025), outline('roof-b', .00005, .0001, .000075)];
  const before = reconcileCandidates([], mapped, roofs, selection);
  const sourceIds = mapped.map(({ id }) => id);
  const estimate = { ...mapped[0], estimated: true, sourceIds };
  const combined = { ...outline(estimate.id, 0, .0001, .00005, true), sourceIds };
  const previouslyVerified = [{ ...before[0], number: '58' }, before[1]];
  const merged = reconcileCandidates(previouslyVerified, [estimate], [combined], selection);
  assert.deepEqual(merged.map(({ id, number }) => [id, number]), [['roof-a', '58'], ['roof-b', undefined]]);
  assert.deepEqual(merged[0].sourceIds, ['roof-a']);

  const restored = reconcileCandidates(merged, mapped, roofs, selection);
  assert.deepEqual(restored.map(({ id, number }) => [id, number]), [['roof-a', '58'], ['roof-b', undefined]]);
  const removed = [removalForHouse(merged[0], estimate, combined)];
  assert.deepEqual(reconcileCandidates([merged[1]], mapped, roofs, selection, removed).map(({ id }) => id), ['roof-b']);

  const uneditedMerge = reconcileCandidates(before, [estimate], [combined], selection);
  assert.deepEqual(uneditedMerge, before);
  const layer = houseFootprintLayer([combined], uneditedMerge, matchEditedOutlines([combined], new Set([estimate.id]), []), selection);
  assert.deepEqual(layer.features.map(({ id, geometry }) => ({ id, geometry })), roofs.map(({ id, geometry }) => ({ id, geometry })));
});

test('a matched row refit consolidates untouched front and rear roof pins', () => {
  const mapped = [{ id: 'front', coordinates: [.000025, 0] }, { id: 'rear', coordinates: [.000028, .00009] }];
  const roofs = mapped.map(({ id, coordinates }) => {
    const y = coordinates[1];
    const { geometry } = areaFeature({ type: 'rectangle', bounds: [0, y, .00005, y + .000055] });
    return { id, geometry, anchor: [.000025, y + .00002] };
  });
  const path = [[-.0001, -.00005], [.0003, -.00005]];
  const previous = reconcileCandidates([], mapped, roofs, selection);
  const candidate = { ...mapped[0], estimated: true, sourceIds: ['front', 'rear'], sourceRoof: roofs[0] };
  const fitted = { ...outline('front', 0, .00005, .000025, true), sourceIds: candidate.sourceIds };
  const updated = reconcileCandidates(previous, [candidate], [fitted], selection, [], undefined, undefined, path);
  assert.deepEqual(updated, reconcileCandidates([], [candidate], [fitted], selection, [], undefined, undefined, path));
  assert.deepEqual(updated.map(({ id, sourceIds }) => [id, sourceIds]), [['front', ['front', 'rear']]]);

  const verified = previous.map((house, index) => ({ ...house, number: String(58 + index * 2),
    streetEntrance: { coordinates: house.coordinates } }));
  const singleGate = reconcileCandidates([verified[0], previous[1]], [candidate], [fitted], selection, [], undefined, undefined, path);
  assert.deepEqual(singleGate.map(({ id, number }) => [id, number]), [['front', '58']]);
  const preserved = reconcileCandidates(verified, [candidate], [fitted], selection, [], undefined, undefined, path);
  assert.deepEqual(preserved.map(({ id, number }) => [id, number]), [['front', '58'], ['rear', '60']]);
});

test('a fitted contour cannot hide the known contours of two kept households', () => {
  const mapped = [{ id: 'roof-a', coordinates: [.000025, 0] }, { id: 'roof-b', coordinates: [.000075, 0] }];
  const roofs = [outline('roof-a', 0, .00005, .000025), outline('roof-b', .00005, .0001, .000075)];
  const saved = reconcileCandidates([], mapped, roofs, selection).map((house, index) => ({
    ...house, ...entrance(house.id, String(58 + index * 2), house.coordinates[0]),
  }));
  for (const sourceIds of [[], ['roof-a', 'roof-b']]) {
    const id = sourceIds[0] ?? 'combined';
    const fitted = [{ id, coordinates: [.00005, 0], estimated: true, sourceIds }];
    const footprints = [{ ...outline(id, 0, .0001, .00005, true), sourceIds }];
    const houses = reconcileCandidates(saved, fitted, footprints, selection);
    const matches = matchEditedOutlines(footprints, new Set([id]), houses);
    const layer = houseFootprintLayer(footprints, houses, matches, selection, 'roof-b');
    assert.deepEqual(layer.features.map(({ id, geometry, properties }) => [id, geometry, properties]), roofs.map((roof, index) => [
      roof.id, roof.geometry, { houseId: roof.id, anchor: roof.anchor, linked: true, estimated: false, active: index === 1 },
    ]));
  }
});

test('a verified fitted home can recover a visible source roof when its contour is missing', () => {
  const source = outline('source', 0, .00005, .000025);
  const fitted = { ...outline(source.id, -.00002, .00007, .000025, true), sourceIds: [source.id] };
  const gate = [.000025, -.00009];
  const home = { id: source.id, coordinates: gate, number: '58', estimated: true, sourceIds: [source.id],
    sourceRoof: source, streetEntrance: { coordinates: gate } };
  const matches = matchEditedOutlines([fitted], new Set([fitted.id]), [home]);
  const existing = houseFootprintLayer([fitted], [home], matches, selection, home.id);
  assert.equal(existing.features[0].properties.estimated, true);
  const recovered = houseFootprintLayer([], [home], matchEditedOutlines([], new Set(), [home]), selection, home.id);
  assert.equal(recovered.features.length, 1);
  assert.equal(recovered.features[0].properties.houseId, home.id);
  assert.equal(recovered.features[0].properties.estimated, false);
  assert.deepEqual(recovered.features[0].geometry, source.geometry);
});

test('a contested estimate keeps the previous cell reserved without adding another home', () => {
  const candidates = [
    { id: 'left', coordinates: [.000025, 0], estimated: true },
    { id: 'right', coordinates: [.000075, 0], estimated: true },
  ];
  const footprints = [outline('left', 0, .00005, .000025, true), outline('right', .00005, .0001, .000075, true)];
  const [left, right] = reconcileCandidates([], candidates, footprints, selection);
  const placed = { ...left, ...entrance(left.id, '58', .00009) };
  const unreadable = { ...right, photoNumber: null };
  assert.deepEqual(reconcileCandidates([placed, unreadable], candidates, footprints, selection, [], undefined, { houseId: placed.id }),
    [placed, unreadable]);
});

test('an entrance on two estimated boundaries claims only the strongest match', () => {
  const door = { ...entrance('estimate-a', '58', .00005), estimated: true };
  const left = outline('estimate-a', 0, .00005, .00002, true);
  const right = outline('estimate-b', .00005, .0001, .000052, true);
  const { claimed, occupiedOutlines } = matchEditedOutlines([left, right], new Set([left.id, right.id]), [door]);
  assert.equal(claimed.get(door.id), left.id);
  assert.deepEqual([...occupiedOutlines], [left.id]);
});

test('new estimates preserve existing evidence without a duplicate marker', () => {
  const candidates = [{ id: 'replacement', coordinates: [.000075, 0], estimated: true },
    { id: 'neighbor', coordinates: [.00015, 0], estimated: true }];
  const footprints = [outline('replacement', 0, .0001, .000075, true), outline('neighbor', .0001, .0002, .00015, true)];
  for (const evidence of [{ number: '58' }, { photoNumber: '58' }, { manual: true }]) {
    const existing = { id: 'old-estimate', coordinates: [.000025, 0], estimated: true, ...evidence };
    const result = reconcileCandidates([existing], candidates, footprints, selection);
    assert.equal(result.length, 2);
    assert.equal(candidateOutlineId(result[0]), 'replacement');
    assert.deepEqual(result[0].coordinates, existing.coordinates);
    for (const [key, value] of Object.entries(evidence)) assert.equal(result[0][key], value);
    assert.equal(result[1].id, candidates[1].id);
  }
});

test('an unreadable photo counts as evidence while untouched manual placement does not', () => {
  assert.equal(hasNumberEvidence({ photoName: 'gate.jpg', photoNumber: null }), true);
  assert.equal(hasNumberEvidence({ manual: true }), false);
});

test('a replacement estimate respects the original roof of a verified gate', () => {
  const house = { ...entrance('roof-a', '58', .000025), outlineId: 'first-estimate', estimated: true, mappedOutlineId: 'roof-a' };
  const replacement = { id: 'second-estimate', coordinates: [.000075, 0], estimated: true, sourceIds: ['roof-a'] };
  const footprints = [outline(replacement.id, .00005, .0001, .000075, true)];
  assert.deepEqual(reconcileCandidates([house], [replacement], footprints, selection), [house]);
  const removed = [removalForHouse(house)];
  assert.deepEqual(reconcileCandidates([], [replacement], footprints, selection, removed), []);
});

test('roof fragments keep one household when a later selection returns just the rear roof', () => {
  const front = { id: 'front', coordinates: [.000025, 0], estimated: true, sourceIds: ['front', 'rear'] };
  const [existing] = reconcileCandidates([], [front], [outline(front.id, 0, .0001, .00004, true)], selection);
  assert.deepEqual(existing.sourceIds, front.sourceIds);
  const verified = { ...existing, ...entrance('front', '58', .000025) };
  const rear = { id: 'rear', coordinates: [.000075, 0] };
  const footprints = [outline(rear.id, .00005, .0001, .000075)];
  const retained = reconcileCandidates([verified], [rear], footprints, selection);
  assert.equal(retained.length, 1);
  assert.equal(retained[0].id, verified.id);
  assert.equal(candidateOutlineId(retained[0]), rear.id);
  assert.equal(retained[0].mappedOutlineId, front.id);
  assert.equal(retained[0].number, '58');
  const rechecked = reconcileCandidates(retained, [rear], footprints, selection, [], undefined,
    { houseId: verified.id, outlineId: rear.id });
  assert.equal(rechecked[0].mappedOutlineId, front.id);
  assert.deepEqual(rechecked[0].sourceIds, front.sourceIds);
  const estimate = { ...rear, estimated: true, sourceIds: [rear.id] };
  const fitted = [{ ...footprints[0], estimated: true, sourceIds: estimate.sourceIds }];
  const recheckedEstimate = reconcileCandidates([verified], [estimate], fitted, selection, [], undefined,
    { houseId: verified.id, outlineId: rear.id });
  assert.equal(recheckedEstimate[0].mappedOutlineId, front.id);
  assert.deepEqual(recheckedEstimate[0].sourceIds, front.sourceIds);
  const mappedFront = { id: front.id, coordinates: front.coordinates };
  const frontShape = outline(front.id, 0, .00005, .000025);
  const mappedFootprints = [frontShape, ...footprints];
  for (const homes of [rechecked, recheckedEstimate]) {
    const restored = reconcileCandidates(homes, [mappedFront, rear], mappedFootprints, selection);
    assert.equal(restored.length, 1);
    assert.equal(candidateOutlineId(restored[0]), front.id);
    const { occupiedOutlines } = matchEditedOutlines(mappedFootprints, new Set([front.id, rear.id]), restored);
    assert.deepEqual(occupiedOutlines, new Set([front.id, rear.id]));
    const previousGate = [.000048, 0];
    const acrossSeam = [.000052, 0];
    const home = { ...restored[0], coordinates: previousGate, streetEntrance: { coordinates: previousGate } };
    assert.equal(insideDifferentRoof(acrossSeam, home, [home], mappedFootprints, [mappedFront, rear]), false);
    assert.equal(findEntranceMatch(mappedFootprints, [mappedFront, rear], home, null, acrossSeam)?.outline, footprints[0]);
    const anotherHome = { id: rear.id, coordinates: rear.coordinates, mappedRoof: footprints[0] };
    assert.equal(insideDifferentRoof(acrossSeam, home, [home, anotherHome], mappedFootprints, [mappedFront, rear]), true);
    const shared = { id: 'distinct', mappedOutlineId: 'distinct', coordinates: [.00012, 0], sourceIds: ['distinct', rear.id] };
    assert.equal(insideDifferentRoof(acrossSeam, home, [home, shared], mappedFootprints, [mappedFront, rear]), true);
  }
  const deleted = [removalForHouse(existing, front)];
  assert.deepEqual(reconcileCandidates([], [rear], footprints, selection, deleted), []);
});

test('the primary roof survives the return of both fragments and keeps a separate refitted neighbor', () => {
  const sourceIds = ['front', 'rear'];
  const original = { id: 'front', coordinates: [.000025, 0], estimated: true, sourceIds };
  const originalOutline = { ...outline('front', 0, .00005, .000025, true), sourceIds };
  const [home] = reconcileCandidates([], [original], [originalOutline], selection);
  const coordinates = [.000025, -.00007];
  const verified = { ...home, coordinates, number: '58', streetEntrance: { coordinates } };
  const mapped = [{ id: 'front', coordinates: original.coordinates }, { id: 'rear', coordinates: [.000025, .0001] }];
  const roofs = [outline('front', 0, .00005, .000025), outline('rear', .00001, .00004, .000025)];
  const mappedAgain = reconcileCandidates([verified], mapped, roofs, selection);
  assert.equal(mappedAgain.length, 1);
  assert.equal(candidateOutlineId(mappedAgain[0]), 'front');
  assert.equal(mappedAgain[0].estimated, false);

  const front = { ...original, sourceIds: ['front'] };
  const neighbor = { id: 'next-front', coordinates: [.000075, 0], estimated: true, sourceIds: ['next-front', 'rear'] };
  const refitted = [{ ...originalOutline, sourceIds: front.sourceIds },
    { ...outline(neighbor.id, .00005, .0001, .000075, true), sourceIds: neighbor.sourceIds }];
  const widened = reconcileCandidates([verified], [front, neighbor], refitted, selection);
  assert.deepEqual(widened.map(({ id, number }) => [id, number]), [['front', '58'], ['next-front', undefined]]);
  const removed = [removalForHouse(verified, original, originalOutline)];
  assert.deepEqual(reconcileCandidates([], [front, neighbor], refitted, selection, removed).map(({ id }) => id), ['next-front']);

  const onlyNeighbor = { ...refitted[1], geometry: outline(neighbor.id, 0, .0001, .000075, true).geometry };
  const clipped = reconcileCandidates([verified], [neighbor], [onlyNeighbor], selection);
  assert.equal(clipped[0], verified);
  assert.deepEqual(clipped.map(({ id, number }) => [id, number]), [['front', '58'], ['next-front', undefined]]);
  assert.deepEqual(reconcileCandidates([], [neighbor], [onlyNeighbor], selection, removed).map(({ id }) => id), ['next-front']);
  const mappedNeighbor = { id: neighbor.id, coordinates: neighbor.coordinates };
  const restored = reconcileCandidates(clipped, [...mapped, mappedNeighbor],
    [...roofs, outline(neighbor.id, .00005, .0001, .000075)], selection);
  assert.deepEqual(restored.map(({ id, number }) => [id, number]), [['front', '58'], ['next-front', undefined]]);

  const newDoor = neighbor.coordinates;
  const moved = { ...verified, coordinates: newDoor, streetEntrance: { coordinates: newDoor } };
  const reassigned = reconcileCandidates([moved], [front, neighbor], refitted, selection, [], undefined,
    { houseId: moved.id, outlineId: neighbor.id });
  assert.equal(reassigned[0].mappedOutlineId, neighbor.id);
  assert.deepEqual(reassigned.map((item) => [candidateOutlineId(item), item.number]), [
    [neighbor.id, '58'], [front.id, undefined],
  ]);
});

test('an explicit entrance in front of a different home claims that roof and leaves the original candidate free', () => {
  const candidates = [
    { id: 'roof-a', coordinates: [.000025, -.00005] },
    { id: 'roof-b', coordinates: [.000075, -.00005] },
  ];
  const footprints = [outline('roof-a', 0, .00005, .000025), outline('roof-b', .00005, .0001, .000075)];
  const frontage = [[-.0001, -.00015], [.0002, -.00015]];
  const [house] = reconcileCandidates([], candidates, footprints, selection);
  const coordinates = [.000075, -.000075];
  const verified = { ...house, number: '58', coordinates, streetEntrance: { coordinates } };
  const target = findEntranceMatch(footprints, candidates, house, frontage, coordinates)?.outline;
  assert.equal(target.id, 'roof-b');
  const corrected = reconcileCandidates([verified], candidates, footprints, selection, [], undefined,
    { houseId: house.id, outlineId: target.id });
  assert.deepEqual(corrected.map((candidate) => [candidateOutlineId(candidate), candidate.number]), [
    ['roof-b', '58'], ['roof-a', undefined],
  ]);
  assert.equal(findEntranceMatch(footprints, candidates, { ...house, coordinates: [.00005, -.000075] }, frontage), null);
});

test('the first verification prefers a measured roof over a neighboring fitted cell', () => {
  const roof = outline('mapped', .000035, .000065, .00005);
  const mappedFit = { ...outline(roof.id, 0, .00005, .000025, true), sourceIds: [roof.id] };
  const adjacentFit = outline('adjacent', .00005, .0001, .000075, true);
  const footprints = [mappedFit, adjacentFit];
  const candidates = [{ id: roof.id, coordinates: [.000025, 0], estimated: true, sourceIds: [roof.id], sourceRoof: roof },
    { id: adjacentFit.id, coordinates: [.000075, 0], estimated: true }];
  const previous = reconcileCandidates([], candidates, footprints, selection);
  const selected = previous[1];
  const coordinates = [.00006, .00004];
  const target = findEntranceMatch(footprints, candidates, selected, null, coordinates)?.outline;
  assert.equal(target, mappedFit);
  const verified = { ...selected, number: '58', coordinates, streetEntrance: { coordinates } };
  const corrected = reconcileCandidates([previous[0], verified], candidates, footprints, selection, [], undefined,
    { houseId: selected.id, outlineId: target.id });
  assert.deepEqual(corrected.map((house) => [candidateOutlineId(house), house.number]), [
    [roof.id, '58'], [adjacentFit.id, undefined],
  ]);
});

test('a competing retained measured roof participates in first verification after its pin is refitted', () => {
  const front = outline('front', 0, .00005, .000025);
  const rear = outline('rear', 0, .00005, .000025);
  const shiftedRear = { ...rear, geometry: areaFeature({ type: 'rectangle', bounds: [0, .00014, .00005, .00024] }).geometry };
  const fitted = { ...front, geometry: areaFeature({ type: 'rectangle', bounds: [0, 0, .00005, .00024] }).geometry,
    estimated: true, sourceIds: [front.id, rear.id] };
  const candidate = { id: front.id, coordinates: [.000025, 0], estimated: true, sourceIds: fitted.sourceIds, sourceRoof: front };
  const selected = { id: front.id, coordinates: candidate.coordinates };
  const stored = { ...entrance(rear.id, '60', .000025), mappedRoof: shiftedRear };
  assert.equal(findEntranceMatch([fitted], [candidate], selected, null, [.000025, .00016], [stored])?.outline, shiftedRear);
});

test('a gate shared by unrelated overlapping roofs is ambiguous regardless of their order', () => {
  const left = outline('left', 0, .00009, .00003);
  const right = outline('right', .000035, .00013, .00009);
  const candidates = [left, right].map(({ id, anchor }) => ({ id, coordinates: anchor }));
  const house = { id: 'another-house', coordinates: [.00006, .00004] };
  assert.equal(findEntranceMatch([left, right], candidates, house), null);
  assert.equal(findEntranceMatch([right, left], [...candidates].reverse(), house), null);
  assert.equal(findEntranceMatch([left, right], candidates, { ...house, id: left.id })?.outline, left);
  assert.equal(findEntranceMatch([left, right], [candidates[1]], house), null);
});

test('a measured roof with a clipped automatic pin can still receive a verified gate', () => {
  const west = { ...outline('west', 0, .00005, .000025), verificationOnly: true };
  const east = outline('east', .00005, .0001, .000075);
  const candidates = [{ id: east.id, coordinates: [.000075, 0] }];
  const footprints = [west, east];
  const [selected] = reconcileCandidates([], candidates, footprints, selection);
  const unverified = matchEditedOutlines(footprints, new Set([east.id]), []);
  assert.deepEqual(houseFootprintLayer(footprints, [selected], unverified, selection).features.map(({ id }) => id), [east.id]);
  const coordinates = [.000025, .00002];
  const target = findEntranceMatch(footprints, candidates, selected, null, coordinates)?.outline;
  assert.equal(target, west);
  const verified = { ...selected, number: '58', coordinates, streetEntrance: { coordinates } };
  const homes = reconcileCandidates([verified], candidates, footprints, selection, [], undefined,
    { houseId: verified.id, outlineId: target.id });
  assert.deepEqual(homes.map((house) => [candidateOutlineId(house), house.number]), [[west.id, '58'], [east.id, undefined]]);
  assert.equal(homes[0].mappedRoof, west);
  const matches = matchEditedOutlines(footprints, new Set([east.id]), [homes[0]]);
  assert.equal(houseFootprintLayer(footprints, homes, matches, selection).features.find(({ id }) => id === west.id).properties.linked, true);
});

test('a clipped roof replaces the provisional slot reached from the same verified gate', () => {
  const clipped = { ...outline('clipped', 0, .00005, .000025), verificationOnly: true };
  const fitted = outline('slot', 0, .00005, .000025, true);
  const candidate = { id: fitted.id, estimated: true, coordinates: [.000025, 0] };
  const footprints = [fitted, clipped];
  const [selected] = reconcileCandidates([], [candidate], footprints, selection);
  const coordinates = [.000025, -.00007];
  const path = [[-.0001, -.00013], [.0002, -.00013]];
  const target = findEntranceMatch(footprints, [candidate], selected, path, coordinates)?.outline;
  assert.equal(target, clipped);
  const verified = { ...selected, number: '58', coordinates, streetEntrance: { coordinates } };
  const homes = reconcileCandidates([verified], [candidate], footprints, selection, [], undefined,
    { houseId: verified.id, outlineId: target.id }, path);
  assert.deepEqual(homes.map((house) => [house.id, mappedOutlineFor(house), house.number]), [[selected.id, clipped.id, '58']]);
  const refreshed = reconcileCandidates(homes, [candidate], footprints, selection, [], undefined, undefined, path);
  assert.deepEqual(refreshed.map((house) => [house.id, mappedOutlineFor(house), house.number]), [[selected.id, clipped.id, '58']]);
});

test('a gate cannot attach to a nearby roof across the frontage road', () => {
  const point = (east, north) => [east / 111_320, north / 111_320];
  const [lng, lat] = point(3, 4);
  const roof = { id: 'north', anchor: [lng, lat], geometry: areaFeature({ type: 'rectangle',
    bounds: [...point(0, 4), ...point(6, 10)] }).geometry };
  const candidates = [{ id: roof.id, coordinates: roof.anchor, roadPoint: point(3, 0) }];
  const frontage = [point(-10, 0), point(15, 0)];
  const home = { id: roof.id, coordinates: point(3, -4) };
  assert.equal(findEntranceMatch([roof], candidates, home, frontage), null);
  assert.equal(findEntranceMatch([roof], candidates, { ...home, coordinates: point(3, 2) }, frontage)?.outline, roof);
});

test('a driveway gate follows its measured roof before closer automatic pins', () => {
  const point = (east, north) => [east / 111_320, north / 111_320];
  const strip = (id, west, low, east, high) => ({ id, anchor: point((west + east) / 2, (low + high) / 2),
    geometry: areaFeature({ type: 'rectangle', bounds: [...point(west, low), ...point(east, high)] }).geometry });
  const setback = strip('setback', 12, 8, 21, 16);
  const adjacent = strip('adjacent', 21, 0, 25, 8);
  const candidates = [{ id: setback.id, coordinates: point(16.5, 8) }, { id: adjacent.id, coordinates: point(23, 0) }];
  const path = [point(-5, -6), point(40, -6)];
  const gate = point(20, .5);
  const selected = { id: setback.id, coordinates: candidates[0].coordinates };
  assert.equal(findEntranceMatch([setback, adjacent], candidates, selected, path, gate)?.outline, setback);
  const other = strip('other', 14, 4, 21, 7);
  assert.equal(findEntranceMatch([setback, adjacent, other], candidates, selected, path, gate), null);
});

test('rechecking a gate uses its own measured roof after the automatic pin is clipped', () => {
  const candidates = [{ id: 'roof-a', coordinates: [.000025, -.00005] }, { id: 'roof-b', coordinates: [.000075, 0] }];
  const roofs = [outline('roof-a', 0, .00005, .000025), outline('roof-b', .00005, .0001, .000075)];
  const frontage = [[-.0001, -.0001], [.0002, -.0001]];
  const [original, neighbor] = reconcileCandidates([], candidates, roofs, selection);
  const originalGate = [.000044, .00001];
  const verified = { ...original, number: '58', coordinates: originalGate, streetEntrance: { coordinates: originalGate } };
  const clipped = areaFeature({ type: 'rectangle', bounds: [-.0001, -.000025, .0002, .0001] });
  const recheckedGate = [.000044, .000035];
  for (const visibleRoofs of [roofs, [roofs[1]]]) {
    const [retained, other] = reconcileCandidates([verified, neighbor], [candidates[1]], visibleRoofs, clipped);
    const rechecked = { ...retained, coordinates: recheckedGate, streetEntrance: { coordinates: recheckedGate } };
    assert.equal(findEntranceMatch(visibleRoofs, [candidates[1]], rechecked, frontage)?.outline, roofs[0]);
    const result = reconcileCandidates([rechecked, other], [candidates[1]], visibleRoofs, clipped);
    assert.deepEqual(result.map((house) => [mappedOutlineFor(house), house.number]), [['roof-a', '58'], ['roof-b', undefined]]);
    assert.deepEqual(result[0].streetEntrance.coordinates, recheckedGate);
  }
});

test('rechecking a verified driveway can keep a setback roof completely outside the selection', () => {
  const point = (east, north) => [east / 111_320, north / 111_320];
  const bounds = (west, south, east, north) => [...point(west, south), ...point(east, north)];
  const roof = (id, west, south) => ({ id, anchor: point(west + 3, south + 3),
    geometry: areaFeature({ type: 'rectangle', bounds: bounds(west, south, west + 6, 16) }).geometry });
  const frontage = [point(-5, -6), point(20, -6)];
  const original = roof('setback', 0, 8);
  const neighbor = roof('neighbor', 6, 2);
  const rear = [point(-5, 20.3), point(20, 20.3)];
  const gate = point(3, 1);
  const verified = { id: original.id, coordinates: gate, streetEntrance: { coordinates: gate }, gateFrontagePath: frontage, number: '58' };
  const nearby = [{ id: neighbor.id, coordinates: point(9, 2), roadPoint: point(9, -6) }];
  for (const roof of ['mappedRoof', 'sourceRoof']) {
    const saved = { ...verified, [roof]: original };
    for (const freshPath of [frontage, null, rear]) {
      assert.deepEqual(findEntranceMatch([neighbor], nearby, saved, freshPath, point(3, 2.5)),
        { outline: original, frontagePath: frontage });
    }
    assert.equal(findEntranceMatch([neighbor], nearby, saved, frontage, point(9, 1)), null);
    assert.equal(findEntranceMatch([neighbor], nearby, saved, frontage, point(9, 3)), null);
  }
  assert.equal(findEntranceMatch([neighbor], nearby, verified, frontage, point(3, 2.5)), null);

  const unrelated = { ...roof('estimate', 40, 0), estimated: true };
  const saved = { ...verified, mappedRoof: original };
  const mapped = { id: original.id, coordinates: point(3, 8) };
  const estimated = { id: unrelated.id, coordinates: point(43, 2), estimated: true };
  assert.equal(findEntranceMatch([original, unrelated], [mapped, estimated], saved, frontage, point(43, 2)), null);
  assert.equal(findEntranceMatch([original], [mapped], saved, frontage, point(6.5, 1)), null);

  const fitted = { id: original.id, coordinates: point(3, 2), estimated: true, sourceIds: [original.id], sourceRoof: original };
  const fittedOutline = { ...original, estimated: true, sourceIds: [original.id] };
  const [candidate] = reconcileCandidates([], [fitted], [fittedOutline], selection);
  assert.equal(candidate.sourceRoof, original);
  assert.equal(candidate.mappedRoof, undefined);
});

test('neighbor roof geometry identifies conflicts even when the saved approach reaches its own roof', () => {
  const point = (east, north) => [east / 111_320, north / 111_320];
  const roof = (id, west, south, east, north) => ({ id, anchor: point((west + east) / 2, (south + north) / 2),
    geometry: areaFeature({ type: 'rectangle', bounds: [...point(west, south), ...point(east, north)] }).geometry });
  const frontage = [point(-5, -6), point(20, -6)];
  const original = roof('setback', 0, 8, 6, 16);
  const neighbor = roof('front', -3, 2, 3, 6);
  const gate = point(5, 1);
  const house = { id: original.id, coordinates: gate, streetEntrance: { coordinates: gate }, mappedRoof: original };
  const moved = point(2.5, 3);
  const mapped = { id: neighbor.id, coordinates: point(0, 2) };
  const fitted = { ...mapped, estimated: true, sourceIds: [neighbor.id], sourceRoof: neighbor };
  const fittedOutline = { ...neighbor, estimated: true, sourceIds: [neighbor.id] };
  assert.equal(findEntranceMatch([neighbor], [mapped], house, frontage, moved), null);
  assert.equal(insideDifferentRoof(moved, house, [house], [neighbor], [mapped]), true);
  assert.equal(insideDifferentRoof(moved, house, [house], [neighbor], []), true);
  const untouched = { id: neighbor.id, coordinates: mapped.coordinates, mappedRoof: neighbor };
  assert.equal(insideDifferentRoof(moved, house, [house, untouched], [], []), true);
  assert.equal(insideDifferentRoof(moved, house, [house], [fittedOutline], [fitted]), true);
  assert.equal(insideDifferentRoof(moved, untouched, [house, untouched], [], []), false);
});

test('rechecking a gate rejects a separately verified roof before its own', () => {
  const point = (east, north) => [east / 111_320, north / 111_320];
  const roof = (id, west, south, east, north) => ({ id, anchor: point((west + east) / 2, (south + north) / 2),
    ...areaFeature({ type: 'rectangle', bounds: [...point(west, south), ...point(east, north)] }) });
  const saved = roof('back', 0, 8, 6, 16);
  const neighbor = roof('front', -3, 2, 3, 6);
  const later = roof('later', 0, 10, 6, 15);
  const path = [point(-10,-6), point(20,-6)];
  const verified = (outline, coordinates) => ({ id: outline.id, coordinates, mappedRoof: outline,
    streetEntrance: { coordinates }, gateFrontagePath: path });
  const selected = verified(saved, point(5,1));
  const gate = point(2.5,1);
  const front = verified(neighbor, point(1,2.3));
  assert.equal(findEntranceMatch([saved], [], selected, path, gate, [front]), null);
  assert.equal(findEntranceMatch([saved, neighbor], [], selected, path, gate), null);
  const unedited = { id: neighbor.id, mappedRoof: neighbor, coordinates: neighbor.anchor };
  assert.equal(findEntranceMatch([saved], [], selected, path, gate, [unedited]), null);
  assert.equal(findEntranceMatch([saved], [], selected, path, point(5,2), [front])?.outline, saved);
  assert.equal(findEntranceMatch([saved], [], selected, path, gate, [verified(later, point(4,10))])?.outline, saved);
});

test('a verified offset gate can follow the same unique mapped driveway match', () => {
  const point = (east, north) => [east / 111_320, north / 111_320];
  const roofs = [0, 11, 22, 33].map((east) => ({ id: String(east), anchor: point(east + 4, 10),
    geometry: areaFeature({ type: 'rectangle', bounds: [...point(east, 6), ...point(east + 8, 14)] }).geometry }));
  const path = [point(-10, -5), point(50, -5)];
  const candidates = roofs.map((roof) => ({ id: roof.id, coordinates: [roof.anchor[0], point(0, 6)[1]],
    roadPoint: [roof.anchor[0], path[0][1]] }));
  const [original] = reconcileCandidates([], candidates, roofs, selection);
  const coordinates = point(8.5, 0);
  const originalMatch = findEntranceMatch(roofs, candidates, original, path, coordinates);
  assert.equal(originalMatch?.outline, roofs[0]);
  const verified = { ...original, coordinates, streetEntrance: { coordinates }, gateFrontagePath: path };
  assert.equal(findEntranceMatch(roofs, candidates, verified, path, point(8.5, 2))?.outline, roofs[0]);
  assert.equal(findEntranceMatch(roofs, candidates, verified, path, point(11.5, 2)), null);
  assert.equal(findEntranceMatch(roofs, candidates, verified, path, point(8.5, -6)), null);
});

test('an estimated outline can reuse a mapped ID at a different location', () => {
  const home = { ...entrance('roof-a', '58', .000025), outlineId: 'slot-b', estimated: true, mappedOutlineId: 'roof-a' };
  const candidates = [{ id: 'slot-b', coordinates: [.000025, 0], estimated: true, sourceIds: [] },
    { id: 'roof-a', coordinates: [.00015, 0], estimated: true, sourceIds: [] }];
  const footprints = [outline('slot-b', 0, .00005, .000025, true), outline('roof-a', .0001, .0002, .00015, true)];
  const result = reconcileCandidates([home], candidates, footprints, selection);
  assert.equal(result.length, 2);
  assert.equal(result[0].id, home.id);
  assert.notEqual(result[1].id, home.id);
  assert.equal(candidateOutlineId(result[1]), 'roof-a');
  const removed = [removalForHouse(result[0], candidates[0], footprints[0])];
  const refreshed = [{ ...candidates[0], coordinates: [.00004, 0] }, candidates[1]];
  assert.deepEqual(reconcileCandidates([], refreshed, footprints, selection, removed).map(({ id }) => id), ['roof-a']);
});

test('a refit matches an outside gate by its previous estimate and leaves the reused ID free', () => {
  const previous = outline('slot-8', 0, .000055, .000025, true);
  const exteriorGate = [.000025, -.00007];
  const home = { id: previous.id, number: '58', coordinates: exteriorGate, estimated: true, estimate: previous,
    streetEntrance: { coordinates: exteriorGate } };
  const candidates = [{ id: 'slot-7', coordinates: [.00004, 0], estimated: true },
    { id: previous.id, coordinates: [.00015, 0], estimated: true }];
  const footprints = [outline('slot-7', .00001, .000075, .00004, true),
    outline(previous.id, .00012, .00018, .00015, true)];

  const result = reconcileCandidates([home], candidates, footprints, selection);
  assert.deepEqual(result.map((house) => [candidateOutlineId(house), house.number]), [['slot-7', '58'], ['slot-8', undefined]]);
  assert.notEqual(result[0].id, result[1].id);

  const removed = [removalForHouse(home, { coordinates: [.000025, 0], estimated: true }, previous)];
  assert.deepEqual(reconcileCandidates([], candidates, footprints, selection, removed).map(({ id }) => id), ['slot-8']);
});

test('a verified gate near its refitted neighbor reserves only the original household', () => {
  const before = outline('previous', 0, .00006, .00003, true);
  const home = { ...entrance('previous', '58', .000054), estimated: true, estimate: before };
  const candidates = [
    { id: 'replacement', coordinates: [.000028, 0], estimated: true },
    { id: 'neighbor', coordinates: [.000059, 0], estimated: true },
  ];
  const footprints = [outline('replacement', 0, .00005, .000028, true), outline('neighbor', .00005, .00011, .00008, true)];
  const result = reconcileCandidates([home], candidates, footprints, selection);
  assert.deepEqual(result.map((house) => [candidateOutlineId(house), house.number]),
    [['replacement', '58'], ['neighbor', undefined]]);
  assert.equal(result[0].estimate, before);
  const removed = [removalForHouse(result[0], candidates[0], footprints[0])];
  assert.deepEqual(reconcileCandidates([], candidates, footprints, selection, removed).map(({ id }) => id), ['neighbor']);
});

test('explicit verification can move a mapped household onto an estimate', () => {
  const confirmed = { ...entrance('mapped', '58', .00008), sourceIds: ['old-fragment'] };
  const candidates = [
    { id: 'mapped', coordinates: [.000025, 0] },
    { id: 'estimated', coordinates: [.000085, 0], estimated: true, sourceIds: ['new-fragment'] },
  ];
  const footprints = [outline('mapped', 0, .00005, .000025), outline('estimated', .00005, .00011, .000085, true)];
  const actual = reconcileCandidates([confirmed], candidates, footprints, selection, [], undefined, { houseId: confirmed.id });
  assert.equal(actual.length, 2);
  assert.equal(candidateOutlineId(actual[0]), 'estimated');
  assert.equal(actual[0].mappedOutlineId, undefined);
  assert.deepEqual(actual[0].sourceIds, ['new-fragment']);
  assert.equal(candidateOutlineId(actual[1]), 'mapped');
});

test('a cached shrink keeps the association of a visible gate whose automatic pin is clipped', () => {
  const previous = outline('old-estimate', 0, .00006, .00003, true);
  const home = { ...entrance('old-estimate', '58', .000054), estimated: true, estimate: previous };
  const candidates = [
    { id: 'replacement', coordinates: [.000025, 0], estimated: true },
    { id: 'neighbor', coordinates: [.000078, 0], estimated: true },
  ];
  const footprints = [outline('replacement', 0, .00005, .000028, true), outline('neighbor', .00005, .00011, .000078, true)];
  const narrowed = areaFeature({ type: 'rectangle', bounds: [.000035, -.0001, .00011, .00015] });
  const result = reconcileCandidates([home], candidates, footprints, narrowed);
  assert.deepEqual(result.map((item) => [candidateOutlineId(item), item.number]),
    [['replacement', '58'], ['neighbor', undefined]]);
});

test('revealing a setback roof preserves its verified gate without adding a second home', () => {
  const point = (east, north) => [east / 111_320, north / 111_320];
  const strip = (west, low, east, high) => areaFeature({ type: 'rectangle',
    bounds: [...point(west, low), ...point(east, high)] });
  const frontage = [point(-5, -6), point(35, -6)];
  const narrow = strip(-1, -1, 31, 5);
  const wide = strip(-1, -1, 31, 15);
  const mapped = Array.from({ length: 5 }, (_, index) => ({
    id: `roof-${index}`, coordinates: point(3 + index * 6, index === 2 ? 6 : 0),
    roofRoadPoint: point(3 + index * 6, -6), roadPoint: point(3 + index * 6, -6),
  }));
  const outlines = mapped.map(({ id, coordinates }, index) => ({
    ...strip(6 * index, index === 2 ? 6 : 0, 6 * (index + 1), 14), id, anchor: coordinates,
  }));
  const estimated = { id: 'estimated-center', coordinates: point(15, 0), estimated: true };
  const estimate = { ...strip(12, 0, 18, 5), id: estimated.id, anchor: point(15, 2.5), estimated: true };
  const shallowCandidates = mapped.map((candidate, index) => index === 2 ? estimated : candidate);
  const shallowOutlines = outlines.map((outline, index) => index === 2 ? estimate : outline);
  const provisional = reconcileCandidates([], shallowCandidates, shallowOutlines, narrow);
  for (const changes of [{ number: '28' }, { manual: true, coordinates: point(15, -.5) }]) {
    const updated = provisional.map((house) => house.id === estimated.id ? { ...house, ...changes } : house);
    const widened = reconcileCandidates(updated, mapped, outlines, wide, [], undefined, undefined, frontage);
    assert.equal(widened.length, 5);
    const matched = widened.find(({ id }) => id === estimate.id);
    assert.equal(candidateOutlineId(matched), mapped[2].id);
    assert.equal(matched.number, changes.number);
    assert.deepEqual(matched.coordinates, changes.coordinates ?? estimated.coordinates);
    const removal = removalForHouse(updated.find(({ id }) => id === estimate.id), estimated, estimate);
    assert.deepEqual(reconcileCandidates(updated.filter(({ id }) => id !== estimate.id), mapped, outlines, wide,
      [removal], undefined, undefined, frontage, { previousSelection: narrow }).map(candidateOutlineId), ['roof-0', 'roof-1', 'roof-3', 'roof-4']);
  }
  for (const [seenWide, gateEast, gateNorth] of [[false, 15, 1], [false, 15, -.5], [true, 15, 1], [true, 12.5, -.5]]) {
    const previous = seenWide ? reconcileCandidates([], mapped, outlines, wide) : [];
    const original = reconcileCandidates(previous, shallowCandidates, shallowOutlines, narrow);
    const position = point(gateEast, gateNorth);
    const estimatedHome = original.find(({ id }) => id === estimated.id);
    const verified = { ...estimatedHome, number: '28', coordinates: position, streetEntrance: { coordinates: position } };
    assert.equal(findEntranceMatch(shallowOutlines, shallowCandidates, verified, frontage)?.outline.id, estimated.id);
    const widened = reconcileCandidates(original.map((home) => home.id === verified.id ? verified : home),
      mapped, outlines, wide, [], undefined, undefined, frontage, { previousSelection: narrow });
    assert.equal(widened.length, 5);
    const home = widened.find(({ id }) => id === verified.id);
    assert.equal(candidateOutlineId(home), mapped[2].id);
    assert.equal(home.number, '28');
    assert.deepEqual(home.streetEntrance.coordinates, position);
    const restored = reconcileCandidates(widened, shallowCandidates, shallowOutlines, narrow, [], undefined, undefined, frontage);
    assert.equal(restored.length, 5);
    assert.equal(candidateOutlineId(restored.find(({ id }) => id === verified.id)), estimated.id);

    const removed = removalForHouse(verified, estimated, estimate);
    const withoutGate = reconcileCandidates(original.filter(({ id }) => id !== verified.id),
      mapped, outlines, wide, [removed], undefined, undefined, frontage, { previousSelection: narrow });
    assert.deepEqual(withoutGate.map(candidateOutlineId), ['roof-0', 'roof-1', 'roof-3', 'roof-4']);
  }
});

test('a moved provisional home does not claim a neighboring roof during containment matching', () => {
  const existing = [
    { id: 'first', coordinates: [.000025, 0], estimated: true },
    { id: 'neighbor', coordinates: [.000075, 0] },
  ];
  const roofs = [outline('first', 0, .00005, .000025, true), outline('neighbor', .00005, .0001, .000075)];
  const previous = reconcileCandidates([], existing, roofs, selection);
  const moved = { ...previous[0], number: '58', manual: true, coordinates: [.000063, .00001] };
  const newRoof = outline('new', .00015, .0002, .000175);
  const expanded = [...existing, { id: newRoof.id, coordinates: newRoof.anchor }];
  const footprints = [...roofs, newRoof];
  const kept = reconcileCandidates([moved, previous[1]], expanded, footprints, selection);
  assert.deepEqual(kept.map(candidateOutlineId), ['first', 'neighbor', 'new']);
  assert.equal(kept[0].number, '58');
  const matches = matchEditedOutlines(footprints, new Set(expanded.map(({ id }) => id)), [moved], undefined, new Set(['neighbor']));
  assert.equal(matches.claimed.get(moved.id), 'first');
});

test('a verified gate from a provisional cell follows a newly revealed fitted setback roof', () => {
  const point = (east, north) => [east / 111_320, north / 111_320];
  const strip = (west, low, east, high) => areaFeature({ type: 'rectangle',
    bounds: [...point(west, low), ...point(east, high)] });
  const path = [point(-6, -6), point(30, -6)];
  const original = { ...strip(10, 0, 16, 12), id: 'provisional', estimated: true, anchor: point(13, 6) };
  const originalPin = { id: original.id, coordinates: point(13, 0), estimated: true };
  const [previous] = reconcileCandidates([], [originalPin], [original], selection);
  const coordinates = point(13, -2);
  const gate = { ...previous, coordinates, number: '58', streetEntrance: { coordinates } };
  const source = { ...strip(13, 2, 19, 9), id: 'roof', anchor: point(16, 5.5) };
  const fitted = { ...strip(16, -3, 22, 9), id: source.id, estimated: true, sourceIds: [source.id], anchor: point(19, 3) };
  const candidate = { id: fitted.id, coordinates: point(19, -3), estimated: true, sourceIds: fitted.sourceIds,
    sourceRoof: source, roofAnchor: source.anchor, roadPoint: point(13, -6) };
  const provisional = { ...strip(10, 0, 16, 9), id: 'adjacent', estimated: true, anchor: point(13, 4.5) };
  const candidates = [candidate, { id: provisional.id, estimated: true, coordinates: point(13, 0) }];
  const footprints = [fitted, provisional];
  const resized = strip(9, -3, 23, 9);
  const homes = reconcileCandidates([gate], candidates, footprints, resized, [], undefined, undefined, path);
  assert.deepEqual(homes.map(candidateOutlineId), [fitted.id, provisional.id]);
  const [house] = homes;
  assert.equal(house.id, gate.id);
  assert.equal(house.number, '58');
  assert.equal(house.streetEntrance, gate.streetEntrance);
  assert.equal(house.sourceRoof, source);
  const matches = matchEditedOutlines(footprints, new Set(candidates.map(({ id }) => id)), [house]);
  assert.equal(houseFootprintLayer(footprints, homes, matches, resized).features.find(({ id }) => id === fitted.id).properties.houseId, gate.id);
  const removal = removalForHouse(gate, originalPin, original);
  assert.deepEqual(reconcileCandidates([], candidates, footprints, resized, [removal], undefined, undefined, path)
    .map(candidateOutlineId), [provisional.id]);
  const conflictingRoad = reconcileCandidates([gate], candidates, footprints, resized, [], undefined, undefined, null,
    { incomingFrontage: path });
  assert.deepEqual(conflictingRoad.map(candidateOutlineId), [provisional.id, fitted.id]);
  assert.equal(mappedOutlineFor(conflictingRoad.find(({ id }) => id === gate.id)), undefined);

  const sameDoorCoordinates = point(13, 0);
  const numbered = { ...previous, coordinates: sameDoorCoordinates, number: '58' };
  const firstRefresh = reconcileCandidates([numbered], candidates, footprints, resized, [], undefined, undefined, path);
  assert.deepEqual(firstRefresh.map(candidateOutlineId), [fitted.id]);
  assert.deepEqual(reconcileCandidates(firstRefresh, candidates, footprints, resized, [], undefined, undefined, path)
    .map(candidateOutlineId), [fitted.id]);

  const previousNeighbors = reconcileCandidates([], candidates, footprints, resized);
  const alreadyOwned = previousNeighbors.map((home) => home.id === provisional.id ? { ...home, number: '58' } : home);
  const unchanged = reconcileCandidates(alreadyOwned, candidates, footprints, resized, [], undefined, undefined, path);
  assert.deepEqual(unchanged.map(candidateOutlineId).sort(), [fitted.id, provisional.id].sort());
  assert.equal(unchanged.find(({ number }) => number === '58')?.id, provisional.id);
});

test('an offset verified gate can reach a newly visible measured roof from its frontage station', () => {
  const point = (east, north) => [east / 111_320, north / 111_320];
  const strip = (west, low, east, high) => areaFeature({ type: 'rectangle',
    bounds: [...point(west, low), ...point(east, high)] });
  const coordinates = point(11.5, 1);
  const gate = { id: 'previous-estimate', estimated: true, coordinates, number: '58', streetEntrance: { coordinates },
    estimate: { ...strip(6, 0, 12, 5), id: 'previous-estimate', estimated: true, anchor: point(9, 2.5) } };
  const roof = { ...strip(9.5, 6, 15.5, 14), id: 'roof', anchor: point(12.5, 10) };
  const candidate = { id: roof.id, coordinates: point(12.5, 6), roadPoint: point(12.5, -6) };
  const path = [point(-5, -6), point(35, -6)];
  const homes = reconcileCandidates([gate], [candidate], [roof], selection, [], undefined, undefined, path);
  assert.deepEqual(homes.map((house) => [house.id, candidateOutlineId(house), house.number]), [[gate.id, roof.id, '58']]);
  assert.deepEqual(homes[0].streetEntrance.coordinates, coordinates);
});

test('a gate with a cleared number still reserves a replacement estimate after a shallow resize', () => {
  const coordinates = [.000075, 0];
  const gate = { id: 'clipped-roof', coordinates, manual: true, gateLocated: true, mappedOutlineId: 'clipped-roof' };
  const candidates = [
    { id: 'left', coordinates: [.000025, 0] },
    { id: 'replacement', coordinates: [.00008, 0], estimated: true },
    { id: 'right', coordinates: [.000125, 0] },
  ];
  const footprints = [outline('left', 0, .00005, .000025), outline('replacement', .00005, .0001, .00008, true),
    outline('right', .0001, .00015, .000125)];
  const resized = areaFeature({ type: 'rectangle', bounds: [-.00001, -.00004, .00016, .00005] });
  const homes = reconcileCandidates([gate], candidates, footprints, resized);
  assert.deepEqual(homes.map(candidateOutlineId), ['replacement', 'left', 'right']);
  assert.deepEqual(homes[0].coordinates, coordinates);
  assert.equal(homes[0].number, undefined);
});

test('a gate in front of a replacement cell keeps its roof association after a shallow resize', () => {
  const mapped = { id: 'setback-roof', coordinates: [.000025, .00006], roofAnchor: [.000025, .00008] };
  const roof = {
    id: mapped.id, anchor: [.000025, .000065],
    geometry: areaFeature({ type: 'rectangle', bounds: [0, .00006, .00005, .0001] }).geometry,
  };
  const [original] = reconcileCandidates([], [mapped], [roof], selection);
  assert.deepEqual(original.roofAnchor, mapped.roofAnchor);
  const coordinates = [.000025, -.00006];
  const gate = { ...original, coordinates, number: '58', streetEntrance: { coordinates } };
  const candidates = [
    { id: 'replacement', coordinates: [.000025, .00002], estimated: true },
    { id: 'neighbor', coordinates: [.000075, .00002], estimated: true },
  ];
  const footprints = candidates.map(({ id, coordinates: anchor }, index) => ({
    id, anchor, estimated: true,
    geometry: areaFeature({ type: 'rectangle', bounds: [index * .00005, .00001, (index + 1) * .00005, .00004] }).geometry,
  }));
  const resized = areaFeature({ type: 'rectangle', bounds: [-.0001, -.0001, .00015, .000045] });
  const fitted = { ...mapped, estimated: true, sourceIds: [mapped.id] };
  const fittedOutline = { ...roof, estimated: true, sourceIds: fitted.sourceIds, anchor: [.000025, .000095] };
  const [firstFit] = reconcileCandidates([], [fitted], [fittedOutline], selection);
  assert.deepEqual(firstFit.roofAnchor, mapped.roofAnchor);
  const fittedGate = { ...firstFit, coordinates, number: '58', streetEntrance: { coordinates } };
  for (const household of [gate, fittedGate, { ...gate, number: '58A', gateLocated: true, streetEntrance: undefined }]) {
    const homes = reconcileCandidates([household], candidates, footprints, resized);
    assert.deepEqual(homes.map(candidateOutlineId), ['replacement', 'neighbor']);
    assert.deepEqual(homes[0].coordinates, coordinates);
    assert.equal(homes[0].number, household.number);
  }
  const removed = [removalForHouse(gate, mapped, roof)];
  assert.deepEqual(reconcileCandidates([], candidates, footprints, resized, removed).map(candidateOutlineId), ['neighbor']);
});

test('the saved roof approach beats containment in a neighboring provisional cell', () => {
  const primary = {
    id: 'roof-a', coordinates: [.00009, .00003], estimated: true, sourceIds: ['roof-a'],
    roofAnchor: [.00009, .00014], roofRoadPoint: [.00009, -.0001],
  };
  const previous = { ...outline(primary.id, .00005, .00018, .00014, true), sourceIds: primary.sourceIds };
  const [original] = reconcileCandidates([], [primary], [previous], selection);
  const coordinates = [.000135, .00001];
  const gate = { ...original, coordinates, number: '58', streetEntrance: { coordinates } };
  const candidates = [
    { id: 'replacement', coordinates: [.00009, 0], estimated: true },
    { id: 'neighbor', coordinates: [.00015, 0], estimated: true },
  ];
  const footprints = [outline('replacement', .00005, .00012, .00009, true),
    outline('neighbor', .00012, .00018, .00015, true)];
  const homes = reconcileCandidates([gate], candidates, footprints, selection);
  assert.deepEqual(homes.map((home) => [candidateOutlineId(home), home.number]), [
    ['replacement', '58'], ['neighbor', undefined],
  ]);
  const removed = [removalForHouse(gate, primary, previous)];
  assert.deepEqual(reconcileCandidates([], candidates, footprints, selection, removed).map(candidateOutlineId), ['neighbor']);
});

test('manually moving a pin in front of its roof keeps one household after a resize', () => {
  for (const estimated of [true, false]) {
    const candidates = [
      { id: 'moved-house', coordinates: [.000025, 0], estimated },
      { id: 'neighbor', coordinates: [.000078, 0], estimated },
    ];
    const footprints = [outline('moved-house', 0, .00005, .000025, estimated),
      outline('neighbor', .00005, .00011, .000078, estimated)];
    const [home] = reconcileCandidates([], candidates, footprints, selection);
    const moved = { ...home, coordinates: [.000025, -.000075], manual: true, mappedOutlineId: mappedOutlineFor(home) };
    for (const south of [-.0001, -.00007]) {
      const narrowed = areaFeature({ type: 'rectangle', bounds: [0, south, .00011, .00015] });
      const actual = reconcileCandidates([moved], candidates, footprints, narrowed);
      assert.deepEqual(actual.map(({ id }) => id), ['moved-house', 'neighbor']);
      assert.deepEqual(actual[0].coordinates, moved.coordinates);
    }
  }
});

test('adding a separate gate inside a mapped footprint keeps both households through a resize', () => {
  const candidates = [
    { id: 'roof-a', coordinates: [.00003, 0] },
    { id: 'roof-b', coordinates: [.00009, 0] },
  ];
  const footprints = [outline('roof-a', 0, .00006, .00003), outline('roof-b', .00006, .00012, .00009)];
  const homes = reconcileCandidates([], candidates, footprints, selection);
  const added = { id: 'manual-addition', coordinates: [.00004, 0], manual: true, added: true };
  const resized = areaFeature({ type: 'rectangle', bounds: [-.0001, -.00015, .0002, .00025] });
  const refreshed = reconcileCandidates([...homes, added], candidates, footprints, resized);
  assert.deepEqual(refreshed.map(candidateOutlineId), ['manual-addition', 'roof-a', 'roof-b']);

  const verified = { ...added, number: '58', streetEntrance: { coordinates: added.coordinates } };
  assert.deepEqual(reconcileCandidates([...homes, verified], candidates, footprints, resized).map(candidateOutlineId),
    ['manual-addition', 'roof-a', 'roof-b']);
  assert.equal(removalForHouse(verified), null);
});

test('a verified independent gate absorbs a newly visible automatic pin at the same door', () => {
  const candidate = { id: 'end-roof', coordinates: [.000025, 0] };
  const roof = outline(candidate.id, 0, .00005, .000025);
  const home = { ...entrance('manual-addition', '58', .0000315), manual: true, added: true };
  const estimate = { ...outline(roof.id, 0, .00006, .000025, true), sourceIds: [roof.id] };
  const fitted = { ...candidate, estimated: true, sourceIds: [roof.id], sourceRoof: roof };
  for (const [pin, contour] of [[candidate, roof], [fitted, estimate]]) {
    const homes = reconcileCandidates([home], [pin], [contour], selection);
    assert.equal(homes.length, 1);
    assert.equal(candidateOutlineId(homes[0]), roof.id);
    assert.equal(pin.estimated ? homes[0].sourceRoof : homes[0].mappedRoof, roof);
    assert.equal(homes[0].streetEntrance, home.streetEntrance);
    assert.equal(homes[0].number, '58');
    const matches = matchEditedOutlines([contour], new Set([roof.id]), homes);
    assert.equal(houseFootprintLayer([contour], homes, matches, selection).features[0].properties.houseId, home.id);
  }
});

test('a manual move across a mapped boundary keeps the original household until verification', () => {
  const candidates = [
    { id: 'roof-a', coordinates: [.000025, 0] },
    { id: 'roof-b', coordinates: [.000075, 0] },
  ];
  const footprints = [outline('roof-a', 0, .00005, .000025), outline('roof-b', .00005, .0001, .000075)];
  const [home] = reconcileCandidates([], candidates, footprints, selection);
  const coordinates = [.00008, 0];
  const moved = { ...home, coordinates, manual: true, mappedOutlineId: mappedOutlineFor(home) };
  const refreshed = reconcileCandidates([moved], candidates, footprints, selection);
  assert.deepEqual(refreshed.map((house) => [house.id, candidateOutlineId(house)]),
    [['roof-a', 'roof-a'], ['roof-b', 'roof-b']]);
  const withoutOriginalRoof = reconcileCandidates([moved], [candidates[1]], [footprints[1]], selection);
  assert.deepEqual(withoutOriginalRoof.map((house) => [house.id, candidateOutlineId(house)]),
    [['roof-a', 'roof-a'], ['roof-b', 'roof-b']]);

  const verified = { ...moved, number: '58', streetEntrance: { coordinates } };
  const reassigned = reconcileCandidates([verified], candidates, footprints, selection, [], undefined, { houseId: verified.id });
  assert.equal(reassigned.length, 2);
  assert.equal(candidateOutlineId(reassigned[0]), 'roof-b');
  assert.equal(candidateOutlineId(reassigned[1]), 'roof-a');
});

test('a manually moved mapped household keeps its source through an estimated row refit', () => {
  const mapped = [
    { id: 'roof-a', coordinates: [.000025, 0] },
    { id: 'roof-b', coordinates: [.000075, 0] },
  ];
  const roofs = [outline('roof-a', 0, .00005, .000025), outline('roof-b', .00005, .0001, .000075)];
  const [original] = reconcileCandidates([], mapped, roofs, selection);
  const moved = {
    ...original, manual: true, coordinates: [.00008, 0], mappedOutlineId: mappedOutlineFor(original),
  };
  const estimates = mapped.map(({ id, coordinates }) => ({
    id: `estimate-${id}`, coordinates, estimated: true, sourceIds: [id],
  }));
  const footprints = [
    { ...outline(estimates[0].id, 0, .00005, .000025, true), sourceIds: ['roof-a'] },
    { ...outline(estimates[1].id, .00005, .0001, .000075, true), sourceIds: ['roof-b'] },
  ];
  const refit = reconcileCandidates([moved], estimates, footprints, selection);
  assert.deepEqual(refit.map(candidateOutlineId), estimates.map(({ id }) => id));
  assert.deepEqual(refit[0].sourceIds, ['roof-a']);
  assert.deepEqual(refit[0].coordinates, moved.coordinates);
  assert.deepEqual(reconcileCandidates(refit, mapped, roofs, selection).map(candidateOutlineId), ['roof-a', 'roof-b']);

  const partial = reconcileCandidates([moved], estimates.slice(1), footprints.slice(1), selection);
  assert.deepEqual(partial.map(candidateOutlineId), ['roof-a', 'estimate-roof-b']);
  assert.equal(partial[0], moved);
});

test('a verified household first found in an estimated row follows its roof source after refitting', () => {
  const sourceId = 'roof-a';
  const first = { id: 'old-slot', coordinates: [.000055, 0], estimated: true, sourceIds: [sourceId] };
  const originalFootprint = { ...outline(first.id, .00003, .00008, .000055, true), sourceIds: [sourceId] };
  const [original] = reconcileCandidates([], [first], [originalFootprint], selection);
  const coordinates = [.00007, -.000075];
  const verified = { ...original, number: '58', coordinates, streetEntrance: { coordinates } };
  assert.equal(verified.mappedOutlineId, undefined);

  const fresh = { ...first, id: 'new-slot', coordinates: [.00008, 0] };
  const neighbor = { id: 'new-neighbor', coordinates: [.00003, 0], estimated: true };
  const candidates = [neighbor, fresh];
  const footprints = [outline(neighbor.id, 0, .00006, .00003, true),
    { ...outline(fresh.id, .00006, .00012, .00008, true), sourceIds: [sourceId] }];
  const actual = reconcileCandidates([verified], candidates, footprints, selection);
  assert.deepEqual(actual.map((house) => [candidateOutlineId(house), house.number]), [
    [fresh.id, '58'], [neighbor.id, undefined],
  ]);
  assert.deepEqual(actual[0].sourceIds, [sourceId]);
  assert.deepEqual(actual[0].streetEntrance.coordinates, coordinates);
});
