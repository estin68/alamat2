import test from 'node:test';
import assert from 'node:assert/strict';
import { countOutcomes, defaultUnreadableReason, filterHouses, houseOutcome, plateLabel } from '../src/surveyHouseOutcomes.js';

const houses = [
  { order: 2, readDone: true, result: { prediction: { plate: '66' } }, effective: { plate: null, reason: 'occluded', reviewStatus: 'pending' } },
  { order: 13, readDone: true, result: { prediction: { plate: '44' } }, effective: { plate: 'B44', reason: 'confirmed', reviewStatus: 'corrected' } },
  { order: 15, readDone: true, result: { plate: 'A40', reason: 'confirmed' } },
  { order: 16, readDone: true, result: { plate: '40', reason: 'confirmed' }, effective: { plate: null, reason: 'unreadable', reviewStatus: 'unreadable' } },
  { order: 17, readDone: false },
];

test('each household has one outcome, including live and older results', () => {
  assert.deepEqual(countOutcomes(houses), { all: 5, confirmed: 2, partial: 0, predicted: 1, unresolved: 1, pending: 1 });
  assert.equal(houseOutcome(houses[1]).plate, 'B44');
  assert.equal(houseOutcome(houses[2]).plate, 'A40');
  assert.equal(houseOutcome(houses[3]).plate, null);
});

test('unverified candidates and predictions rejected as belonging to another house stay off its confirmed label', () => {
  const rejected = {
    readDone: true, effective: { plate: null, reviewStatus: 'located', reason: 'wrong_house' },
    reviews: [{ action: 'rejected' }, { action: 'located' }], result: { prediction: { plate: '66' } },
  };
  assert.equal(houseOutcome(rejected).kind, 'unresolved');
  assert.equal(houseOutcome({ readDone: true, effective: { reason: 'ambiguous', plate: '12' } }).kind, 'unresolved');
  assert.equal(houseOutcome({ result: { candidate: '68' } }).plate, null);
});

test('search and review filters intersect the same categories used in the totals and map', () => {
  const reasons = { occluded: '门牌被遮挡' };
  const orders = options => filterHouses(houses, { outcome: 'all', review: '', search: '', ...options }, reasons).map(h => h.order);
  assert.deepEqual(orders({ outcome: 'predicted' }), [2]);
  assert.deepEqual(orders({ outcome: 'confirmed', search: 'ｂ４４', review: 'reviewed' }), [13]);
  assert.deepEqual(orders({ search: '遮挡' }), [2]);
  assert.deepEqual(orders({ search: '第 ２ 户' }), [2]);
  assert.deepEqual(orders({ search: 'Home ２' }), [2]);
  assert.deepEqual(orders({ outcome: 'pending' }), [17]);
  assert.deepEqual(orders({ outcome: 'confirmed', review: 'pending' }), [15]);
  assert.deepEqual(orders({ outcome: 'unresolved', search: '40' }), []);
});

test('owned, partly visible numbers appear as observed prefixes and do not count as full or predicted', () => {
  const house = {
    order: 3,
    readDone: true,
    result: { reason: 'partial_plate', visiblePrefix: '29', ownershipVerified: true, readsAgreed: true,
      prediction: { plate: '27' } },
    effective: { reason: 'partial_plate', plate: null, visiblePrefix: '29', plateStatus: 'unresolved' },
  };
  assert.deepEqual(houseOutcome(house), { kind: 'partial', plate: '29', reason: 'partial_plate' });
  assert.equal(plateLabel('partial', '29'), '29…');
  assert.equal(countOutcomes([house]).confirmed, 0);
  assert.deepEqual(filterHouses([house], { outcome: 'partial', review: '', search: '29' }, {}), [house]);
  assert.equal(houseOutcome({ ...house, effective: { reason: 'wrong_house', plate: null, reviewStatus: 'rejected' } }).kind,
    'unresolved');
});

test('the manual review form uses an accepted reason for a partial or conflicting reading', () => {
  assert.equal(defaultUnreadableReason('partial_plate'), 'unreadable');
  assert.equal(defaultUnreadableReason('conflicting_reads'), 'not_visible');
  assert.equal(defaultUnreadableReason('occluded'), 'occluded');
});
