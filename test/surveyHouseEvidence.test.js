import test from 'node:test';
import assert from 'node:assert/strict';
import { evidencePair, photoGatePosts, savedHousePhotos } from '../src/surveyHouseEvidence.js';

test('neighbors on one panorama show their individual sighted openings after reload', () => {
  const run = 'census', sha256 = 'b'.repeat(64);
  const left = {sha256, leftPost: [275, 598], rightPost: [475, 606]};
  const right = {sha256, leftPost: [475, 606], rightPost: [683, 599]};
  const rightPhoto = {...own, role: 'exterior', photoUrl: '/right', reading: {},
    search: {gateReference: {run, ...right, photoPosts: [[145, 780], [832, 722]]}}};
  const archived = '/survey-evidence/census/frontage/' + sha256;
  const leftHouse = {gateBoundary: {run, views: [left]}, shots: [rightPhoto]};
  const rightHouse = {gateBoundary: {run, views: [right]}, shots: [rightPhoto]};
  assert.equal(evidencePair(leftHouse).overview, archived);
  assert.equal(evidencePair(rightHouse).overview, '/right');
  assert.deepEqual(photoGatePosts(leftHouse, archived), [left.leftPost, left.rightPost]);
  assert.deepEqual(photoGatePosts(rightHouse, '/right'), rightPhoto.search.gateReference.photoPosts);
  assert.equal(photoGatePosts(leftHouse, '/right'), null);
  rightPhoto.search.captureSource = 'native';
  rightPhoto.pose = {fov: 38};
  assert.deepEqual(photoGatePosts(rightHouse, '/right'), [[210, 728], [771, 681]]);
  rightPhoto.search.captureSource = 'static_fallback';
  assert.deepEqual(photoGatePosts(rightHouse, '/right'), rightPhoto.search.gateReference.photoPosts);
});

const neighbor = {attempt: 1, role: 'exterior', photoUrl: '/neighbor', reading: {reason: 'wrong_house',
  belongs: false, zoom: {literal: '31', reason: 'confirmed', photoUrl: '/neighbor-crop'}}};
const own = {attempt: 2, role: 'gate', photoUrl: '/gate', reading: {belongs: true, reason: 'incomplete_views'}};

test('a projected number never borrows the neighboring gate or its readable number', () => {
  const house = {shots: [neighbor, own], result: {attempt: 1, reason: 'wrong_house', prediction: {plate: '31'}}};
  assert.deepEqual(evidencePair(house), {overview: '/gate', crop: null});
  assert.deepEqual(evidencePair({...house, shots: [neighbor]}), {overview: null, crop: null});
});

test('show only the crop matching the effective full number or visible prefix', () => {
  const shot = {...own, reading: {belongs: true, zoom: {reason: 'partial_plate', visiblePrefix: '29', photoUrl: '/digits'}}};
  const house = {shots: [shot], result: {attempt: 2, reason: 'partial_plate', visiblePrefix: '29',
    readsAgreed: true, ownershipVerified: true}};
  assert.deepEqual(evidencePair(house), {overview: '/gate', crop: '/digits'});
  const changed = {...house, reviews: [{action: 'corrected', attempt: 2}], effective: {plate: '29A', reason: 'confirmed'}};
  assert.deepEqual(evidencePair(changed), {overview: '/gate', crop: null});
  assert.deepEqual(evidencePair({...changed, reviews: [{action: 'rejected'}]}), {overview: null, crop: null});
});

test('an independently verified crop must point at the recorded source digest', () => {
  const shot = {...own, sha256: 'own-digest'};
  const house = {shots: [shot], result: {reason: 'confirmed', plate: '21'},
    predictionVerification: {status: 'corrected', evidence: [{attempt: 2, literal: '21', zoomUrl: '/checked', sourceDigest: 'wrong'}]}};
  assert.equal(evidencePair(house).crop, null);
  house.predictionVerification.evidence[0].sourceDigest = shot.sha256;
  assert.equal(evidencePair(house).crop, '/checked');
});

test('a later verified zoom can supersede the first ownership flag only for its own frame', () => {
  const shot = {...neighbor, sha256: 'source', reading: {...neighbor.reading,
    zoom: {literal: '31', reason: 'confirmed', photoUrl: '/verified-crop', sourceDigest: 'source'}}};
  const result = {attempt: 1, plate: '31', reason: 'confirmed', source: 'zoom', ownershipVerified: true, readsAgreed: true};
  assert.equal(evidencePair({shots: [shot], result}).crop, '/verified-crop');
  assert.equal(evidencePair({shots: [{...shot, sha256: 'other'}], result}).crop, null);
  assert.equal(evidencePair({shots: [shot], result: {...result, ownershipVerified: false}}).crop, null);
});

test('saved evidence includes all views once and labels views aimed at a neighboring home', () => {
  const sha = 'a'.repeat(64);
  const home = {
    shots: [
      {...own, reading: {...own.reading, zoom: {photoUrl: '/crop', detailUrl: '/full-detail'}}},
      neighbor,
      {attempt: 3, role: 'detail', photoUrl: '/unreadable', sha256: 'original',
        reading: { zoom: { sourceDigest: 'wrong-file', photoUrl: '/discard' } }},
    ],
    result: {attempt: 2, reason: 'partial_plate', visiblePrefix: '51', readsAgreed: true, ownershipVerified: true,
      frontageReference: {run: 'survey', sha256: sha}},
    gateBoundary: {run: 'survey', views: [{sha256: sha}]},
    predictionVerification: {evidence: [{attempt: 3, sourceDigest: 'original', zoomUrl: '/recheck'}]},
  };
  const gallery = savedHousePhotos(home);
  assert.deepEqual(new Set(gallery.map(photo => photo.src)),
    new Set(['/gate', '/crop', '/full-detail', '/neighbor', '/neighbor-crop', '/unreadable', '/recheck',
      '/survey-evidence/survey/frontage/' + sha]));
  assert.equal(gallery.filter(photo => photo.src.includes('/frontage/')).length, 1);
  assert.equal(gallery.find(photo => photo.src === '/crop').original, '/gate');
  assert.equal(gallery.find(photo => photo.src === '/recheck').original, '/unreadable');
  assert.ok(gallery.find(photo => photo.src === '/neighbor').title.includes('Possibly a neighbouring home'));
});
