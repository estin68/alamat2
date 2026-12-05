import assert from 'node:assert/strict';
import test from 'node:test';
import { orderHouses, matchRowNumbers } from '../src/houseNumbers.js';

const houses = [
  { id: 'a', coordinates: [101.934, 2.7608] },
  { id: 'b', coordinates: [101.9341, 2.76069] },
  { id: 'c', coordinates: [101.9342, 2.7606] },
  { id: 'd', coordinates: [101.93433, 2.7605] },
];

test('confirming endpoint numbers keeps the original house order and supplies no number outside them', () => {
  const original = orderHouses(houses).map(({ id }) => id);
  const confirmed = houses.map((h, i) => i === 1 ? { ...h, number: '14' } : i === 2 ? { ...h, number: '16' } : h);
  const ordered = orderHouses(confirmed);
  assert.deepEqual(ordered.map(({ id }) => id), original);
  assert.equal(ordered.find((h) => h.id === 'a').number, undefined);
  assert.equal(ordered.find((h) => h.id === 'd').number, undefined);
});

test('a short frontage path cannot tie the remaining houses in source order', () => {
  const row = [0, 1, 2, 3].map((i) => ({
    id: String(i),
    coordinates: [101.934 + i * .00006, 2.76062],
  }));
  const partial = [[101.93398, 2.76055], [101.93408, 2.76055]];
  assert.deepEqual(orderHouses(row.toReversed(), null, partial).map(({ id }) => id),
    ['0', '1', '2', '3']);
});

test('order follows the nearest stretch of road when the frontage bends beyond the houses', () => {
  const point = (east, north) => [101.934 + east / 111_320, 2.7606 + north / 111_320];
  const row = [
    { id: 'a', coordinates: point(3, 0) },
    { id: 'b', coordinates: point(10, 15) },
    { id: 'c', coordinates: point(14, 0) },
    { id: 'd', coordinates: point(21, 0) },
  ];
  const path = [point(-5, -6), point(26, -6), point(77, 24.6)];
  assert.deepEqual(orderHouses(row.toReversed(), null, path).map(({ id }) => id), ['a', 'b', 'c', 'd']);
});

test('aligns displaced same-side directory points when a confirmed number anchors the row', () => {
  const point = (east, north) => [101.934 + east / 111_320, 2.7606 + north / 111_320];
  const frontage = [point(0, 0), point(150, 0)];
  const row = Array.from({ length: 16 }, (_, index) => ({
    id: String(index + 1), coordinates: point(15 + 7.2 * index, 10), number: index === 4 ? '58' : undefined,
  }));
  const pins = [11.2, 17.9, 24.6, 31.3, 37.9, 44.6, 51.3, 57.9, 64.4, 71, 77.7, 84.4, 91, 97.7, 105.3, 112, 131.2];
  const addresses = new Map(pins.map((east, index) => {
    const number = String(66 - index * 2);
    return [number, { number, point: point(east, 9) }];
  }));
  const opposite = new Map(pins.slice(0, 16).map((east, index) => {
    const number = String(67 - index * 2);
    return [number, { number, point: point(east, -9) }];
  }));

  assert.deepEqual({ ...matchRowNumbers(row, frontage, opposite) }, {});
  const unanchored = row.map((house) => ({ ...house, number: undefined }));
  assert.deepEqual({ ...matchRowNumbers(unanchored, frontage, addresses) }, {});
  const matches = matchRowNumbers(row, frontage, new Map([...addresses, ...opposite]));
  assert.deepEqual(row.map(({ id }) => matches[id]), [
    '66', '64', '62', '60', '58', '56', '54', '52', '50', '48', '46', '44', '42', '40', '38', '36',
  ]);
  const reversed = matchRowNumbers(row.toReversed(), frontage.toReversed(), new Map([...addresses, ...opposite]));
  assert.deepEqual(reversed, matches);

  const conflicting = row.map((house) => house.id === '11' ? { ...house, number: '48' } : house);
  assert.deepEqual({ ...matchRowNumbers(conflicting, frontage, addresses) }, {});

  addresses.delete('66');
  assert.deepEqual({ ...matchRowNumbers(row, frontage, addresses) }, {});
});

test('aligns a fully mapped terrace with directory points and respects separate roof matches', () => {
  const point = (east, north) => [101.934 + east / 111_320, 2.7606 + north / 111_320];
  const frontage = [point(-5, 0), point(30, 0)];
  const houses = Array.from({ length: 4 }, (_, index) => ({
    id: `roof-${index}`, coordinates: point(index * 6, 5), estimated: false,
  }));
  const addresses = new Map(houses.map(({ coordinates }, index) => {
    const number = String(58 + index * 2);
    return [number, { number, point: coordinates }];
  }));
  const matches = matchRowNumbers(houses, frontage, addresses, new Map([['roof-1', addresses.get('60')]]));
  assert.deepEqual(houses.map(({ id }) => matches[id]), ['58', '60', '62', '64']);
  const conflict = matchRowNumbers(houses, frontage, addresses, new Map([['roof-1', addresses.get('62')]]));
  assert.deepEqual({ ...conflict }, {});
  addresses.set('62', { ...addresses.get('62'), roofHouseId: 'roof-3' });
  assert.deepEqual({ ...matchRowNumbers(houses, frontage, addresses) }, {});
});

test('retains exact directory pairs after shrinking to two or three adjacent homes', () => {
  const point = (east, north) => [101.934 + east / 111_320, 2.7606 + north / 111_320];
  const frontage = [point(-5, 0), point(30, 0)];
  const houses = [3, 9, 15, 21].map((station, index) => ({ id: String(index), coordinates: point(station, 5) }));
  const addresses = new Map(houses.map(({ coordinates }, index) => {
    const number = String(12 + index * 2);
    return [number, { number, point: coordinates }];
  }));
  for (const count of [2, 3]) {
    const selected = houses.slice(-count);
    const matches = matchRowNumbers(selected, frontage, addresses);
    assert.deepEqual(selected.map(({ id }) => matches[id]), ['14', '16', '18'].slice(-count));
    const missing = new Map(addresses);
    missing.delete('18');
    assert.deepEqual({ ...matchRowNumbers(selected, frontage, missing) }, {});
  }
});

test('a neighboring end pin cannot replace a missing house number', () => {
  const point = (east, north = 0) => [101.934 + east / 111_320, 2.7606 + north / 111_320];
  const frontage = [point(-12, -6), point(30, -6)];
  const houses = [3, 9, 15, 21].map((station, index) => ({ id: String(index), coordinates: point(station) }));
  const pins = [[10, -.5], [12, 3], [14, 9], [16, 15]];
  const addresses = new Map(pins.map(([number, station]) => [String(number), { number: String(number), point: point(station) }]));
  assert.deepEqual({ ...matchRowNumbers(houses, frontage, addresses) }, {});
  addresses.set('18', { number: '18', point: point(21) });
  assert.deepEqual(houses.map(({ id }) => matchRowNumbers(houses, frontage, addresses)[id]), ['12', '14', '16', '18']);
});

test('truncated road endpoints cannot project an outside pin into a selected terrace slot', () => {
  const point = (east, north = 0) => [101.934 + east / 111_320, 2.7606 + north / 111_320];
  const frontage = [point(1.5, -6), point(12, -6), point(17, -6), point(17, -6)];
  const homes = [3, 9, 15].map((station, index) => ({ id: String(index), coordinates: point(station) }));
  const addresses = (pins) => new Map(pins.map(([number, station]) => [
    number, { number, point: point(station) },
  ]));
  const outside = addresses([['10', -.5], ['12', 8.7], ['14', 14.7]]);
  const valid = addresses([['12', .5], ['14', 8.7], ['16', 17.5]]);
  for (const [row, road] of [[homes, frontage], [homes.toReversed(), frontage.toReversed()]]) {
    assert.deepEqual({ ...matchRowNumbers(row, road, outside) }, {});
    assert.deepEqual({ ...matchRowNumbers(row, road, valid) }, { 0: '12', 1: '14', 2: '16' });
  }
});
