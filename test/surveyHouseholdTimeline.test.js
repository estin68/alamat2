import test from 'node:test';
import assert from 'node:assert/strict';
import { householdTimeline, surveyEntrance } from '../src/surveyHouseholdTimeline.js';
import { gatePhotoUrls, photoGatePosts, plateEvidencePhoto } from '../src/surveyHouseEvidence.js';

const point = { lat: 2.76, lng: 101.93 };
const home = { id: 'one', order: 1, boundaryStatus: 'gate_only', mapGeometry: null,
  gateBoundary: { mapPoint: point }, shots: [], readDone: true, result: { reason: 'confirmed', plate: '61' } };
const other = { id: 'two', order: 2, shots: [] };
const run = { state: 'completed', phase: 'complete', houses: [home, other] };

test('a verified number does not settle roof ownership, and a gate-only survey links to its measured entrance', () => {
  const story = householdTimeline(home, run);
  assert.match(story.roof.text, /roof boundary still needs review/);
  assert.equal(story.gate.state, 'done');
  assert.equal(story.plate.plate, '61');
  assert.equal(story.preferred, 'plate');
  assert.deepEqual(surveyEntrance(home), point);
  assert.equal(surveyEntrance({ ...home, reviews: [{action: 'rejected'}] }), null);
  const correctedPoint = { lat: 2.7601, lng: 101.931 };
  assert.deepEqual(surveyEntrance({ ...home, reviews: [{action: 'rejected'}, {action: 'located', point: correctedPoint}],
    effective: { entranceStatus: 'verified', primary: correctedPoint } }), correctedPoint);
});

test('live camera actions belong to one household and stop on pause, disconnect and retry', () => {
  const active = { ...run, state: 'running', phase: 'read', cameraActivity: { houseId: 'one', action: 'magnify' } };
  assert.match(householdTimeline(home, active).activity, /Enlarging the number on home 1/);
  assert.equal(householdTimeline(home, active).activeStep, 'plate');
  for (const changed of [{state: 'paused'}, {phase: 'report'}, {problem: {retryAt: 1}}, {cameraActivity: { houseId: 'two', action: 'move' }}]) {
    assert.equal(householdTimeline(home, { ...active, ...changed }).activeStep, null);
  }
  assert.equal(householdTimeline(home, active, {}, true).activeStep, null);
});

test('pending, partial, inferred, human and saved outcomes keep their evidence and provenance separate', () => {
  const cases = [
    [{ result: null, readDone: false }, 'pending', 'Waiting to read'],
    [{ result: {reason: 'partial_plate', visiblePrefix: '29', readsAgreed: true, ownershipVerified: true} }, 'partial', 'Some characters are legible'],
    [{ result: {prediction: {plate: '60'}} }, 'predicted', 'Estimated from verified numbers'],
    [{ reviews: [{action: 'corrected'}], effective: {reason: 'confirmed', plate: 'B44'} }, 'confirmed', 'Manually verified'],
    [{ result: null, savedConfirmation: {confirmedPlate: '62'} }, 'confirmed', 'Verified from a saved record'],
  ];
  for (const [data, kind, text] of cases) {
    const story = householdTimeline({...home, ...data}, run);
    assert.equal(story.plate.kind, kind);
    assert.ok(story.plate.text.includes(text));
  }
});

test('gate pairing images retain their own posts, and stale photographs cannot substantiate a different number', () => {
  const view = { sha256: 'c'.repeat(64), leftPost: [200,600], rightPost: [700,650] };
  const gate = {run: 'census', pairingViews: [view], views: [{...view}, {sha256: 'bad'}]};
  const [url] = gatePhotoUrls(gate);
  assert.equal(gatePhotoUrls(gate).length, 1);
  assert.deepEqual(photoGatePosts({gateBoundary: gate},url), [view.leftPost, view.rightPost]);
  const shot = {attempt: 2, photoUrl: '/front', reading: {belongs: true, literal: '61'}};
  const house = {...home, shots: [shot], result: {...home.result, attempt: 2}};
  assert.equal(plateEvidencePhoto(house, {}), '/front');
  assert.equal(plateEvidencePhoto({...house, result: {...house.result, plate: '62'}}, {}), null);
  assert.equal(plateEvidencePhoto({...house, shots: [], effective: {reason: 'confirmed', plate: '62'},
    result: {...house.result, readsAgreed: true, ownershipVerified: true, frontageReference: {run: 'census', ...view}}}, {}), null);
  assert.equal(plateEvidencePhoto({...house, result: {reason:'wrong_house', prediction:{plate:'61'}}}, {crop:'/other'}), null);
  assert.equal(plateEvidencePhoto({...house, result: null, savedConfirmation:{confirmedPlate:'61'}}, {crop:'/stale'}), null);
});
