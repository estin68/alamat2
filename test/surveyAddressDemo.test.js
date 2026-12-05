import test from 'node:test';
import assert from 'node:assert/strict';
import { addressDemoMapFeatures, addressSurveyDemoFor, prepareAddressSurveyDemo } from '../src/surveyAddressDemo.js';

const selection = { type: 'Polygon', coordinates: [[[101,2],[101.001,2],[101,2.001],[101,2]]] };
const anchor = { lat: 2.0002, lng: 101.0002 };

function savedProof(example, extras = {}) {
  return {
    id: example.houseId, order: 6, anchor, geometry: selection,
    result: { attempt: 2, plate: example.plate, reason: 'confirmed', ownershipVerified: true, readsAgreed: true },
    shots: [
      { attempt: 1, role: 'exterior', photoUrl: '/first.jpg', reading: { reason: 'wrong_house', belongs: false } },
      { attempt: 2, role: 'detail', photoUrl: '/proof.jpg', sha256: 'digest',
        reading: { reason: 'confirmed', belongs: true, literal: example.plate,
          zoom: { reason: 'confirmed', literal: example.plate, photoUrl: '/crop.png', sourceDigest: 'digest' } } },
    ],
    ...extras,
  };
}

test('the two demo addresses match exact streets and full local addresses only', () => {
  const full = '58, Jalan Desa Temiang 3, Taman Desa Temiang, 70200 Seremban, Negeri Sembilan';
  assert.equal(addressSurveyDemoFor(full).plate, '58');
  assert.equal(addressSurveyDemoFor('  ６１, jalan desa temiang 1. ').plate, '61');
  for (const other of ['58 Jalan Desa Temiang 2', '158 Jalan Desa Temiang 3',
    '58 Jalan Desa Temiang 30', '58 Jalan Desa Temiang 3, Johor', '']) {
    assert.equal(addressSurveyDemoFor(other), null);
  }
});

test('the whole row appears before the final reveal, which confirms only the target estimate', () => {
  const example = addressSurveyDemoFor('58 Jalan Desa Temiang 3');
  const target = savedProof(example, { predictionVerification: { prediction: {
    plate: '58', step: -2, anchors: [{order: 4, plate: '62'}, {order: 8, plate: '54'}],
  } } });
  const homes = [
    { id: 'a', order: 4, result: { reason: 'confirmed', plate: '62' }, anchor, geometry: selection },
    target,
    { id: 'guess', order: 7, result: { prediction: { plate: '56' } }, anchor, geometry: selection },
    { id: 'b', order: 8, result: { reason: 'confirmed', plate: '54' }, anchor, geometry: selection },
    { id: 'letter', order: 13, result: { reason: 'confirmed', plate: 'B44' }, anchor, geometry: selection },
  ];
  const run = {id: example.runId, state: 'completed', selection, houses: homes};
  const replay = prepareAddressSurveyDemo(example, run);
  assert.deepEqual(replay.photos.map(photo => photo.src), ['/first.jpg', '/proof.jpg', '/crop.png']);
  const [guessFrame, finalFrame] = replay.frames.slice(-2);
  assert.equal(guessFrame.stage, 'estimate');
  assert.equal(guessFrame.photos, undefined);
  assert.match(replay.frames.at(-3).detail, /neighboring home/);
  assert.ok(guessFrame.showRowNumbers && finalFrame.showRowNumbers);
  const estimate = addressDemoMapFeatures(replay, guessFrame);
  assert.deepEqual(estimate.map(item => item.confirmedPlate), ['62', undefined, undefined, '54', 'B44']);
  assert.equal(estimate.find(item => item.selected).predictedPlate, '58');
  assert.equal(estimate.find(item => item.id === 'guess').predictedPlate, '56');
  const found = addressDemoMapFeatures(replay, finalFrame);
  assert.deepEqual(found.filter(item => !item.selected), estimate.filter(item => !item.selected));
  assert.equal(found.find(item => item.selected).confirmedPlate, '58');
  assert.equal(found.find(item => item.selected).predictedPlate, null);
  assert.deepEqual(finalFrame.photos.map(photo => photo.src), ['/proof.jpg', '/crop.png']);

  const croppedFromWrongSource = {...target, shots: target.shots.map(view => view.attempt === 2
    ? {...view, reading: {...view.reading, zoom: {...view.reading.zoom, sourceDigest: 'wrong'}}} : view)};
  assert.throws(() => prepareAddressSurveyDemo(example, {...run, houses: [homes[0], croppedFromWrongSource, ...homes.slice(2)]}), /close-up/);
});

test('block evidence uses each home’s own number photo and keeps estimates on the map', () => {
  const example = addressSurveyDemoFor('58 Jalan Desa Temiang 3');
  const target = savedProof(example);
  const letter = savedProof({ houseId: 'letter', plate: 'B44' }, { order: 4 });
  const proof = letter.shots[1];
  letter.shots[1] = { ...proof, photoUrl: '/b44.jpg',
    reading: { ...proof.reading, zoom: { ...proof.reading.zoom, photoUrl: '/b44.png' } } };
  const guess = { ...target, id: 'guess', order: 5, result: { prediction: { plate: '60' } } };
  const run = { id: example.runId, state: 'completed', selection, houses: [guess, target, letter] };
  const replay = prepareAddressSurveyDemo(example, run);
  assert.deepEqual(replay.block.photos.map(({ label, src, original }) => [label, src, original]), [
    ['B44', '/b44.png', '/b44.jpg'], ['58', '/crop.png', '/proof.jpg'],
  ]);
  assert.equal(replay.block.counts.all, 3);
  assert.equal(replay.block.counts.predicted, 1);
  const map = addressDemoMapFeatures(replay, replay.frames.at(-1), true);
  assert.equal(map.find(item => item.id === 'letter').readOnly, false);
  assert.equal(map.find(item => item.id === 'guess').predictedPlate, '60');
  assert.equal(map.find(item => item.id === 'guess').readOnly, true);
});

test('61 uses the recorded gate without inventing a verified roof outline', () => {
  const example = addressSurveyDemoFor('61 Jalan Desa Temiang 1');
  const sha256 = 'a'.repeat(64);
  const target = savedProof(example, { order: 1, boundaryStatus: 'gate_only', mapGeometry: null,
    gateBoundary: { mapPoint: anchor, run: example.runId, cue: '右侧门柱。', views: [{ sha256 }] } });
  const neighbor = { id: 'neighbor', order: 2, anchor, geometry: selection, result: { reason: 'confirmed', plate: '49/1' } };
  const replay = prepareAddressSurveyDemo(example, { id: example.runId, state: 'completed', selection, houses: [target, neighbor] });
  assert.ok(replay.frames.some(frame => frame.stage === 'gate'));
  assert.equal(replay.estimate, null);
  const last = replay.frames.at(-1);
  assert.equal(last.showRowNumbers, true);
  const [gate, adjoining] = addressDemoMapFeatures(replay, last);
  assert.equal(gate.geometry, null);
  assert.equal(gate.confirmedPlate, '61');
  assert.deepEqual(gate.primary, anchor);
  assert.equal(adjoining.confirmedPlate, '49/1');
});

test('61 replays the follow-up block estimates before revealing its independently verified gate', () => {
  const example = addressSurveyDemoFor('61, Jalan Desa Temiang 1, Taman Desa Temiang, 70200 Seremban, Negeri Sembilan');
  const target = savedProof(example, { order: 1, boundaryStatus: 'gate_only', mapGeometry: null,
    gateBoundary: { mapPoint: anchor } });
  const superseded = { id: 'old-outline', order: 2, anchor, geometry: selection };
  const run = { id: example.runId, state: 'completed', selection, houses: [target, superseded] };
  const estimate = { id: 'next-entrance', order: 1, anchor, geometry: selection, result: { prediction: { plate: '57' } } };
  const verified = savedProof({ houseId: 'neighbor-proof', plate: '51' }, { order: 2 });
  const proof = verified.shots[1];
  verified.shots[1] = { ...proof, photoUrl: '/51.jpg',
    reading: { ...proof.reading, zoom: { ...proof.reading.zoom, photoUrl: '/51.png' } } };
  const followUp = { id: example.followUpRunId, state: 'completed', selection, houses: [estimate, verified], evidenceUrl: '/follow-up.html' };
  const replay = prepareAddressSurveyDemo(example, run, followUp);
  const estimateFrame = replay.frames.find(frame => frame.stage === 'estimate');
  const finalFrame = replay.frames.at(-1);
  assert.ok(estimateFrame?.showRowNumbers);
  assert.deepEqual(replay.block.photos.map(({ label, src, original }) => [label, src, original]), [
    ['61', '/crop.png', '/proof.jpg'], ['51', '/51.png', '/51.jpg'],
  ]);
  assert.equal(replay.block.evidenceUrl, '/follow-up.html');
  assert.deepEqual(replay.block.counts, { all: 3, confirmed: 2, partial: 0, predicted: 1, unresolved: 0, pending: 0 });
  const labels = frame => addressDemoMapFeatures(replay, frame).map(({ id, confirmedPlate, predictedPlate }) =>
    [id, confirmedPlate ?? null, predictedPlate]);
  assert.deepEqual(labels(estimateFrame), [[target.id, null, null], [estimate.id, null, '57'], [verified.id, '51', null]]);
  assert.deepEqual(labels(replay.frames.find(frame => frame.stage === 'verify')), labels(estimateFrame));
  assert.deepEqual(labels(finalFrame), [[target.id, '61', null], [estimate.id, null, '57'], [verified.id, '51', null]]);
  const gallery = addressDemoMapFeatures(replay, finalFrame, true);
  assert.deepEqual(gallery.filter(house => !house.readOnly).map(house => house.id), [target.id, verified.id]);
  assert.equal(run.houses.length, 2);
});
