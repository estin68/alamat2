import assert from 'node:assert/strict';
import test from 'node:test';
import { pairHousePhotos } from '../src/addressApi.js';
import { isOnFrontage } from '../src/lineGeometry.js';

const houses = ['a', 'b', 'c', 'd'].map((id) => ({ id }));
const photos = ['3.jpg', '10.jpg', '4.jpg', '1.jpg'].map((name) => ({ name }));

test('a missing photo cannot shift the rest of a row onto the wrong home', () => {
  assert.deepEqual(pairHousePhotos(houses, photos.slice(1)), []);
});

test('full rows are paired by numeric filename order and can be reversed before reading', () => {
  const summary = (pairs) => pairs.map(({ house, file }) => [house.id, file.name]);
  assert.deepEqual(summary(pairHousePhotos(houses, photos)), [
    ['a', '1.jpg'], ['b', '3.jpg'], ['c', '4.jpg'], ['d', '10.jpg'],
  ]);
  assert.deepEqual(summary(pairHousePhotos(houses, photos, true)), [
    ['a', '10.jpg'], ['b', '4.jpg'], ['c', '3.jpg'], ['d', '1.jpg'],
  ]);
});

test('a panorama on a parallel road is rejected while a nearby shared panorama is accepted', () => {
  const path = [[101.934, 2.7606], [101.9345, 2.7606]];
  const requested = [101.93412, 2.7606];
  assert.equal(isOnFrontage([101.93419, 2.76062], requested, path), true);
  assert.equal(isOnFrontage([101.93412, 2.7607], requested, path), false);
  assert.equal(isOnFrontage([101.93448, 2.7606], requested, path), false);
});
