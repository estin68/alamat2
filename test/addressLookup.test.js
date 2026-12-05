import assert from 'node:assert/strict';
import test from 'node:test';
import { lookupAreaAddresses } from '../src/addressLookup.js';
import { areaFeature } from '../src/area.js';

const street = 'Jalan Desa Temiang 3';
const bounds = [101.93, 2.76, 101.932, 2.761];
const selection = areaFeature({ type: 'rectangle', bounds });
const outline = (id, west, east) => ({
  id, ...areaFeature({ type: 'rectangle', bounds: [west, bounds[1], east, bounds[3]] }),
});

function pointMatch(number, x, params = {}) {
  const road = params.street ?? street;
  return {
    location: { x, y: 2.7605 },
    address: { Addr_type: params.type ?? 'PointAddress', AddNum: number, StAddr: `${number} ${road}`, Match_addr: `${number} ${road}, Seremban` },
  };
}

test('uses the returned rooftop position, deduplicates nearby matches, and filters other roads', async ({ mock }) => {
  const positions = [101.9301, 101.9306, 101.9307, 101.931, 101.9311].map((lng) => [lng, 2.7605]);
  const responses = [pointMatch('58', 101.9307), pointMatch('58', 101.9307),
    pointMatch('56', 101.9303, { street: 'Jalan Desa Temiang 4' }),
    pointMatch('34', 101.931, { type: 'StreetAddress' }), pointMatch('12', 101.933)];
  mock.method(globalThis, 'fetch', async (url) => {
    assert.equal(url.searchParams.get('forStorage'), 'false');
    const index = positions.findIndex((point) => point.join(',') === url.searchParams.get('location'));
    return Response.json(responses[index]);
  });

  const result = await lookupAreaAddresses({ positions, selection, bounds, street, signal: new AbortController().signal,
    footprints: [outline('first', 101.93, 101.9305), outline('second', 101.9305, 101.931)] });

  assert.equal(result.addresses.length, 1);
  assert.equal(result.byHouse.get('second')?.number, '58');
  assert.equal(result.byHouse.has('first'), false);
  assert.equal(result.failures, 0);
});

test('checks a missing sequence number against the address index and leaves a shared footprint pending', async ({ mock }) => {
  const positions = [101.9301, 101.9303, 101.9305, 101.9307, 101.9309, 101.9311].map((lng) => [lng, 2.7605]);
  const numbers = ['68', '66', '64', '60', '60', '58'];
  const queries = [];
  mock.method(globalThis, 'fetch', async (url) => {
    if (url.pathname.endsWith('/findAddressCandidates')) {
      const query = url.searchParams.get('SingleLine');
      queries.push(query);
      const match = pointMatch('62', 101.9306);
      return Response.json({ candidates: [{ location: match.location, attributes: match.address }] });
    }
    const index = positions.findIndex((point) => point.join(',') === url.searchParams.get('location'));
    return Response.json(pointMatch(numbers[index], index === 4 ? positions[3][0] : positions[index][0]));
  });

  const result = await lookupAreaAddresses({ positions, selection, bounds, street, signal: new AbortController().signal,
    footprints: [outline('shared', 101.9305, 101.9308)] });

  assert.deepEqual(queries, [`62 ${street}, Seremban`]);
  assert.equal(result.byHouse.has('shared'), false);
  assert.deepEqual(result.addresses.map(({ number }) => number), ['58', '60', '62', '64', '66', '68']);
});

test('keeps shifted coordinates off estimated houses and checks missing anchored numbers by exact address', async ({ mock }) => {
  const positions = [101.9302, 101.9304, 101.9306, 101.9308].map((lng) => [lng, 2.7605]);
  const reverse = [pointMatch('64', 101.9302), pointMatch('46', 101.9304), pointMatch('44', 101.9306), pointMatch('34', 101.9308)];
  const queries = [];
  mock.method(globalThis, 'fetch', async (url) => {
    assert.equal(url.searchParams.get('forStorage'), 'false');
    if (url.pathname.endsWith('/findAddressCandidates')) {
      const query = url.searchParams.get('SingleLine');
      queries.push(query);
      const match = query.startsWith('66 ') ? pointMatch('66', 101.9302) : pointMatch('34', 101.9308);
      return Response.json({ candidates: [{ location: match.location, attributes: match.address }] });
    }
    const index = positions.findIndex((point) => point.join(',') === url.searchParams.get('location'));
    return Response.json(reverse[index]);
  });

  const result = await lookupAreaAddresses({ positions, selection, bounds, street, signal: new AbortController().signal,
    referenceNumbers: ['66', '64', '36'],
    footprints: [{ ...outline('tenth', 101.9303, 101.9305), estimated: true }] });

  assert.deepEqual(queries, [`66 ${street}, Seremban`, `36 ${street}, Seremban`]);
  assert.equal(result.byHouse.size, 0);
  assert.ok(result.byNumber.has('46'));
  assert.ok(result.byNumber.has('66'));
  assert.equal(result.byNumber.has('36'), false);
  assert.ok(result.addresses.some(({ number }) => number === '34'));
});

test('checks the single gap in a short row without treating the returned number as a matched house', async ({ mock }) => {
  const positions = [101.9301, 101.9305, 101.9309].map((lng) => [lng, 2.7605]);
  const queries = [];
  let foundType = 'StreetAddress';
  mock.method(globalThis, 'fetch', async (url) => {
    if (url.pathname.endsWith('/findAddressCandidates')) {
      queries.push(url.searchParams.get('SingleLine'));
      const match = pointMatch('16', positions[1][0], { type: foundType });
      return Response.json({ candidates: [{ location: match.location, attributes: match.address }] });
    }
    return Response.json(url.searchParams.get('location') === positions[0].join(',')
      ? pointMatch('14', positions[0][0]) : pointMatch('18', positions[2][0]));
  });
  const options = { positions, footprints: [], selection, bounds, street, signal: new AbortController().signal };

  const approximate = await lookupAreaAddresses(options);
  assert.deepEqual([...approximate.byNumber.keys()], ['14', '18']);

  foundType = 'PointAddress';
  const exact = await lookupAreaAddresses(options);
  assert.deepEqual(queries, [`16 ${street}, Seremban`, `16 ${street}, Seremban`]);
  assert.deepEqual([...exact.byNumber.keys()], ['14', '16', '18']);
  assert.equal(exact.byHouse.size, 0);
});

test('checks the ends of an estimated row automatically and excludes addresses outside the selection', async ({ mock }) => {
  const positions = [101.9302, 101.9304, 101.9306, 101.9308].map((lng) => [lng, 2.7605]);
  const reverse = positions.map(([lng], index) => pointMatch(String(64 - index * 2), lng));
  const queries = [];
  mock.method(globalThis, 'fetch', async (url) => {
    if (url.pathname.endsWith('/findAddressCandidates')) {
      const number = url.searchParams.get('SingleLine').split(' ')[0];
      queries.push(number);
      const match = pointMatch(number, number === '66' ? 101.93005 : 101.9321);
      return Response.json({ candidates: [{ location: match.location, attributes: match.address }] });
    }
    const index = positions.findIndex((point) => point.join(',') === url.searchParams.get('location'));
    return Response.json(reverse[index]);
  });

  const result = await lookupAreaAddresses({ positions, selection, bounds, street, footprints: [],
    checkRowEnds: true, signal: new AbortController().signal });
  assert.deepEqual(queries, ['56', '66']);
  assert.ok(result.byNumber.has('66'));
  assert.equal(result.byNumber.has('56'), false);
});

test('keeps point addresses on neighboring terrace roofs as unassigned clues', async ({ mock }) => {
  const left = [101.93023, 2.7605];
  const right = [101.9303, 2.7605];
  const isolated = [101.9307, 2.7605];
  const positions = [left, right, isolated];
  mock.method(globalThis, 'fetch', async (url) => {
    const [lng] = url.searchParams.get('location').split(',').map(Number);
    return Response.json(pointMatch(lng === left[0] ? '62' : lng === right[0] ? '60' : '48', lng));
  });

  const footprints = [
    { ...outline('first', 101.9302, 101.93026), anchor: left },
    { ...outline('second', 101.93026, 101.93035), anchor: right },
    { ...outline('third', 101.93055, 101.931), anchor: isolated },
  ];
  const result = await lookupAreaAddresses({ positions, selection, bounds, street, footprints, signal: new AbortController().signal });

  assert.ok(result.byNumber.has('62'));
  assert.ok(result.byNumber.has('60'));
  assert.deepEqual([...result.byHouse.keys()], ['third']);

  const narrowBounds = [bounds[0], bounds[1], 101.93026, bounds[3]];
  const cropped = await lookupAreaAddresses({
    positions: [left], selection: areaFeature({ type: 'rectangle', bounds: narrowBounds }), bounds: narrowBounds, street,
    footprints: [footprints[0]], neighborAnchors: new Map(footprints.map(({ id, anchor }) => [id, anchor])),
    signal: new AbortController().signal,
  });
  assert.ok(cropped.byNumber.has('62'));
  assert.equal(cropped.byHouse.has('first'), false);
});

test('drops directory results on a known roof whose verified gate is outside the crop', async ({ mock }) => {
  const positions = [101.9302, 101.9306].map((lng) => [lng, 2.7605]);
  const excluded = outline('outside', 101.9305, 101.9307);
  const excludedAddress = pointMatch('60', positions[1][0]);
  mock.method(globalThis, 'fetch', async (url) => {
    if (url.pathname.endsWith('/findAddressCandidates')) {
      return Response.json({ candidates: [{ location: excludedAddress.location, attributes: excludedAddress.address }] });
    }
    return Response.json(url.searchParams.get('location') === positions[0].join()
      ? pointMatch('58', positions[0][0]) : excludedAddress);
  });
  const result = await lookupAreaAddresses({
    positions, selection, bounds, street, footprints: [outline('visible', 101.9301, 101.9303)],
    excludedAddresses: [excluded], referenceNumbers: ['60'], signal: new AbortController().signal,
  });
  assert.deepEqual([...result.byNumber.keys()], ['58']);
  assert.equal(result.byHouse.get('visible')?.number, '58');
  assert.deepEqual(result.addresses.map(({ number }) => number), ['58']);
});

test('a clipped verified estimate excludes only its own number from that footprint', async ({ mock }) => {
  const positions = [101.93055, 101.93065].map((lng) => [lng, 2.7605]);
  const estimated = { ...outline('outside-fit', 101.9305, 101.9307), number: '60' };
  mock.method(globalThis, 'fetch', async (url) => {
    const [lng] = url.searchParams.get('location').split(',').map(Number);
    return Response.json(pointMatch(lng === positions[0][0] ? '58' : '60', lng));
  });
  const result = await lookupAreaAddresses({
    positions, selection, bounds, street, footprints: [], excludedAddresses: [estimated],
    signal: new AbortController().signal,
  });
  assert.deepEqual([...result.byNumber.keys()], ['58']);
  assert.deepEqual(result.addresses.map(({ number }) => number), ['58']);
});

test('a crop can retain a rooftop address supported by exactly one linked measured roof', async ({ mock }) => {
  const narrowBounds = [bounds[0], bounds[1], bounds[2], 2.7603];
  const narrow = areaFeature({ type: 'rectangle', bounds: narrowBounds });
  const positions = [101.9302, 101.9305, 101.9308, 101.9311, 101.9315].map((lng) => [lng, 2.7602]);
  const responses = [pointMatch('58', 101.9302), pointMatch('60', 101.9305), pointMatch('62', 101.9308),
    pointMatch('64', 101.9311, { street: 'Other Road' }), pointMatch('66', 101.9315)];
  const footprints = [
    outline('retained', 101.9301, 101.9303),
    outline('first-overlap', 101.9304, 101.9306),
    outline('second-overlap', 101.93045, 101.93065),
    { ...outline('estimate', 101.93075, 101.9309), estimated: true },
    outline('narrow', 101.931, 101.9312),
  ];
  mock.method(globalThis, 'fetch', async (url) => {
    const index = positions.findIndex((point) => point.join(',') === url.searchParams.get('location'));
    return Response.json(responses[index]);
  });
  const result = await lookupAreaAddresses({ positions, footprints, selection: narrow, bounds: narrowBounds, street,
    signal: new AbortController().signal });
  assert.deepEqual([...result.byNumber.keys()], ['58']);
  assert.equal(result.byNumber.get('58').roofHouseId, 'retained');
  assert.equal(result.byHouse.get('retained')?.number, '58');
});
