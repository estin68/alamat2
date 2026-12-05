import assert from 'node:assert/strict';
import test from 'node:test';
import { addressQueryReadiness, mapRangeReadiness, readStreetFrame } from '../src/addressApi.js';
import { areaFeature } from '../src/area.js';
import { bracketedStreetClues, checkStreetTargets, findDoorPanorama, googleStreetPoint, matchesDoorLabel, readStreetClue, streetGeocodeRequest } from '../src/addressStreetSearch.js';
import { streetViewImageUrl, streetViewMetadataUrl } from '../src/googleMaps.js';
import { distinctEntranceEstimates, entranceInSelection } from '../src/streetEntranceSearch.js';
import { findVerifiedEntrance, forgetVerifiedEntrance, saveVerifiedEntrance } from '../src/verifiedEntrances.js';

const scope = { postcode: '70000', city: 'Seremban', locality: 'Taman Contoh', state: 'Negeri Sembilan' };
const street = { street: 'Jalan Contoh 1', paths: [[[102, 3], [102.003, 3]]] };
const point = { lng: 102.001, lat: 3 };

test('an estimated entrance must reach the selection on the photographed side of the street', () => {
  const selection = areaFeature({ type: 'rectangle', bounds: [102.0009, 2.9998, 102.0011, 2.99995] });
  const view = { viewpoint: { point, heading: 180 } };
  const accepted = { status: 'estimated', point: { ...point, lat: 2.9999 } };
  assert.equal(entranceInSelection(accepted, view, street.paths[0], selection), true);
  assert.equal(entranceInSelection({ ...accepted, point }, view, street.paths[0], selection), false);
  assert.equal(entranceInSelection({ ...accepted, point: { ...point, lat: 3.0001 } }, view, street.paths[0], selection), false);
  assert.equal(entranceInSelection({ ...accepted, point: { ...point, lng: 102.0013, lat: 2.9999 } }, view, street.paths[0], selection), false);
});

test('the neighboring camera query uses the same official street-view service as its image', () => {
  const url = new URL(streetViewMetadataUrl(point, 'test-key'));
  assert.equal(url.origin + url.pathname, 'https://maps.googleapis.com/maps/api/streetview/metadata');
  assert.equal(url.searchParams.get('location'), '3,102.001');
  assert.equal(url.searchParams.get('source'), 'google');
});

test('saved gates preserve the approved view and only match the same numbered frontage', () => {
  const entries = new Map();
  const storage = {
    get length() { return entries.size; },
    key: (index) => [...entries.keys()][index],
    getItem: (key) => entries.get(key),
    setItem: (key, value) => entries.set(key, value),
    removeItem: (key) => entries.delete(key),
  };
  const mark = {
    street: 'Jln. Contoh 1', number: '16', coordinates: [102.001, 2.99996],
    viewpoint: { point, pano: 'session-only', heading: 184, pitch: -3, zoom: 1.3 },
  };
  const key = saveVerifiedEntrance(mark, null, storage);
  const distantRoad = { ...street, paths: [[[102, 3.003], [102.003, 3.003]]] };
  assert.equal(findVerifiedEntrance(distantRoad, '16', storage), null);
  assert.equal(findVerifiedEntrance(street, '16A', storage), null);
  assert.deepEqual(findVerifiedEntrance(street, '16', storage)?.viewpoint, { point, heading: 184, pitch: -3, zoom: 1.3 });
  saveVerifiedEntrance({ ...mark, viewpoint: { ...mark.viewpoint, heading: 175 } }, key, storage);
  assert.equal(findVerifiedEntrance(street, '16', storage)?.viewpoint.heading, 175);
  // Each outer mark is within 3 m of the middle one, but the outer gates disagree.
  const adjacent = [-0.000024, 0.000024].map((offset) =>
    saveVerifiedEntrance({ ...mark, coordinates: [mark.coordinates[0] + offset, mark.coordinates[1]] }, null, storage));
  assert.equal(findVerifiedEntrance(street, '16', storage), null);
  adjacent.forEach((id) => forgetVerifiedEntrance(id, storage));
  forgetVerifiedEntrance(key, storage);
  assert.equal(findVerifiedEntrance(street, '16', storage), null);
});

test('an address needs an explicit five-digit postcode before lookup', () => {
  assert.equal(addressQueryReadiness('14 Temiang 70200'), 'short_address');
  for (const address of [
    '14, Jalan 1, Taman Contoh, 70000 Seremban',
    '70000 Seremban, Taman Contoh, Jalan 1, No. 14',
    'No.12345, Taman Contoh 70000',
    '１４Ａ，Jalan Contoh，７００００ Seremban',
    '8 Jalan Desa Temiang 1, 70200.',
    'Jalan Desa Temiang 1, 8, 70200 Seremban',
    'Jalan Desa Temiang 1 8 70200 Seremban',
    'Jalan 2/12, 8, 70200',
  ]) {
    assert.equal(addressQueryReadiness(address), 'ready', address);
  }
  for (const address of [
    '8 Jalan Desa Temiang 1', '8 Jalan Desa Temiang 1 7020', '14 Jalan 1', '14 Taman Contoh', 'No.12345, Taman Contoh',
    'Jalan Desa Temian 1, 10, 7020 Seremban', 'Jalan Meranti 12, 8',
  ]) {
    assert.equal(addressQueryReadiness(address), 'missing_postcode', address);
  }
  for (const place of [
    '14', 'Jalan Desa Temiang 1', '70000 Seremban', 'Taman Contoh', 'KLIA 2', 'KLIA 2 64000',
    'Jalan Desa Temiang 1, Taman Desa Temiang', 'Jalan 1, Taman Desa Temiang',
    'Jalan Desa Temiang 1, Taman Desa Temiang, 70200', 'Jalan 2/12, Taman Contoh 2',
  ]) {
    assert.equal(addressQueryReadiness(place), null, place);
  }
});

test('map range searches require an explicit postcode for each named scope', () => {
  for (const query of ['Taman Desa Temiang', 'Jln. Desa Temiang 3, Taman Desa Temiang', '13, Jalan Desa Temiang 1']) {
    assert.equal(mapRangeReadiness(query), 'missing_postcode');
    assert.equal(mapRangeReadiness(query + ', ７０２００'), 'ready');
  }
  assert.equal(mapRangeReadiness('No. 12345, Jalan Contoh'), 'missing_postcode');
  assert.equal(mapRangeReadiness('Leong Thin Keat'), null);
});

function result({ types = ['route'], road = 'Jln. Contoh 1', postcode = scope.postcode, location = point } = {}) {
  return {
    types,
    address_components: [
      { types: ['route'], long_name: road },
      { types: ['postal_code'], long_name: postcode },
      { types: ['country'], short_name: 'MY' },
    ],
    geometry: { location: { toJSON: () => location } },
  };
}

test('Google only receives the canonical street and public area', () => {
  assert.deepEqual(streetGeocodeRequest(street.street, { ...scope, houseNumber: '14' }), {
    address: 'Jalan Contoh 1, Taman Contoh, Seremban, Negeri Sembilan',
    componentRestrictions: { country: 'MY', postalCode: '70000' },
    region: 'my',
  });
});

test('same-name routes outside the surveyed street and geographic centroids cannot guide the search', () => {
  const otherMatches = [
    result({ types: ['locality'] }),
    result({ road: 'Jalan Contoh 2' }),
    result({ postcode: '60000' }),
    result({ location: { ...point, lat: 3.001 } }),
  ];
  assert.equal(googleStreetPoint(otherMatches, street, scope.postcode), null);
  assert.deepEqual(googleStreetPoint([...otherMatches, result()], street, scope.postcode), point);
});

test('the street view label must match the full street and number', () => {
  const matching = { shortDescription: 'No. 14a Jln. Contoh 1' };
  assert.equal(matchesDoorLabel(matching, street.street, '14A'), true);
  assert.equal(matchesDoorLabel(matching, street.street, '14'), false);
  assert.equal(matchesDoorLabel(matching, 'Jalan Contoh 11', '14A'), false);
  assert.equal(matchesDoorLabel({ description: '14 Jalan Contoh 1, Seremban' }, street.street, '14'), true);
});

function panorama(pano, label, location, adjacent) {
  return {
    location: { pano, shortDescription: label, latLng: { toJSON: () => location } },
    links: adjacent.map((id) => ({ pano: id })),
  };
}

test('the search follows adjacent street-view points and rejects a matching label off the street', async () => {
  const start = panorama('start', '18 Jalan Contoh 1', point, ['wrong-road', 'next']);
  const target = { ...point, lng: 102.0012 };
  const network = {
    'wrong-road': panorama('wrong-road', '14 Jalan Contoh 1', { ...point, lat: 3.001 }, ['start']),
    next: panorama('next', '16 Jalan Contoh 1', { ...point, lng: 102.0011 }, ['start', 'target']),
    target: panorama('target', '14 Jalan Contoh 1', target, ['next']),
  };
  const candidate = { ...street, references: [{ number: '10', point: [102.0013, 2.99996] }] };
  const requests = [];
  const service = { getPanorama: async (options) => {
    requests.push(options);
    return { data: network[options.pano] };
  } };
  const match = await findDoorPanorama(service, start, candidate, '14', new AbortController().signal);
  assert.deepEqual(match, { pano: 'target', point: target, heading: 155, pitch: 0, zoom: 0 });
  assert.deepEqual(requests, [{ pano: 'wrong-road' }, { pano: 'next' }, { pano: 'target' }]);
  assert.equal(await findDoorPanorama(service, start, candidate, '14A', new AbortController().signal), null);
});

test('prefers a head-on panorama on the same frontage even when its camera label names a neighbor', async () => {
  const frontage = { id: 'some-candidate', roadPoint: [point.lng, point.lat],
    coordinates: [point.lng, point.lat - .0001], frontagePath: street.paths[0] };
  const next = panorama('direct', '12 Jalan Contoh 1', point, []);
  const wrongRoad = panorama('across-block', '10 Jalan Contoh 1', { ...point, lat: point.lat - .0001 }, []);
  const start = panorama('angled', '10 Jalan Contoh 1', { ...point, lng: point.lng + .00014 }, ['direct', 'across-block']);
  const panoramas = { direct: next, 'across-block': wrongRoad };
  const service = { getPanorama: async ({ pano }) => ({ data: panoramas[pano] }) };
  const viewpoint = await findDoorPanorama(service, start, street, '10', new AbortController().signal, frontage);
  assert.deepEqual(viewpoint, { pano: 'direct', point, heading: 180, pitch: -3, zoom: .8, frontageId: 'some-candidate' });
});

test('a static frontage image requests the already-selected camera rather than geocoding the address again', () => {
  const viewpoint = { pano: 'chosen/pano', heading: 171.52, pitch: -3 };
  const url = new URL(streetViewImageUrl(viewpoint, 'test-key'));
  assert.equal(url.origin + url.pathname, 'https://maps.googleapis.com/maps/api/streetview');
  assert.equal(url.searchParams.get('pano'), viewpoint.pano);
  assert.equal(url.searchParams.get('heading'), '171.52');
  assert.equal(url.searchParams.get('pitch'), '-3');
  assert.equal(url.searchParams.get('fov'), '48');
  assert.equal(new URL(streetViewImageUrl({ ...viewpoint, fov: 28 }, 'test-key')).searchParams.get('fov'), '28');
  assert.equal(url.searchParams.get('return_error_code'), 'true');
  assert.equal(url.searchParams.has('location'), false);
  assert.equal(streetViewImageUrl({ ...viewpoint, heading: undefined }, 'test-key'), null);
});

test('saved door views only bracket plausible missing numbers on the same side and street', () => {
  const first = { houseNumber: '14', viewpoint: { pano: 'first', point, heading: 180 } };
  const other = { houseNumber: '18', viewpoint: { pano: 'other', point: { ...point, lng: point.lng + .00018 }, heading: 180 } };
  const targets = bracketedStreetClues(street.paths, [first, other], ['14', '15', '16', '16', '20']);
  assert.deepEqual(targets.map(({ number }) => number), ['16']);
  assert.ok(targets[0].aims.every((aim) => aim[1] < point.lat));
  assert.deepEqual(bracketedStreetClues(street.paths, [first, { ...other, viewpoint: { ...other.viewpoint, heading: 0 } }], ['16']), []);
});

test('an area scan skips the neighboring plate and centers the matched inscription', async () => {
  const [path] = street.paths;
  const target = { number: '16', path, center: [point.lng, point.lat],
    aims: [[point.lng, point.lat - .00009], [point.lng, point.lat - .00010]] };
  const frames = [];
  const reading = await readStreetClue(target, [{ point, pano: 'frontage' }], street.street, async (pose, name) => {
    assert.equal(name, street.street);
    assert.equal(pose.fov, 28);
    assert.equal(Object.hasOwn(pose, 'number'), false);
    frames.push(pose);
    const number = frames.length === 1 ? '18' : '16';
    return { number, status: 'read', literal: `${number}-J1`, center: [.75, .5], detail: 'data:image/jpeg;base64,AA==' };
  }, new AbortController().signal);
  assert.equal(frames.length, 2);
  assert.equal(reading.literal, '16-J1');
  assert.equal(reading.viewpoint.pano, 'frontage');
  assert.ok(reading.viewpoint.heading > 180 && reading.viewpoint.heading < 190);
});

test('street checks preserve completed reads and no-results when another target fails', async () => {
  const targets = ['14', '16', '18'].map((number) => ({ number }));
  const signal = new AbortController().signal;
  const result = await checkStreetTargets(targets, signal, ({ number }) => {
    if (number === '16') throw new Error('Temporary request failure');
    return number === '14' ? { literal: '14' } : null;
  }, 3);

  assert.deepEqual([...result], [['14', { literal: '14' }], ['18', null]]);
  assert.deepEqual(targets.filter(({ number }) => !result.has(number)), [{ number: '16' }]);
});

test('an unreadable alternate camera does not hide a temporary frame failure', async () => {
  const target = { number: '16', path: street.paths[0], center: [point.lng, point.lat],
    aims: [[point.lng, point.lat - .00009]] };
  const cameras = [{ point, pano: 'temporarily-unavailable' }, { point, pano: 'alternate' }];
  const signal = new AbortController().signal;
  const read = async ({ pano }) => ({ status: pano === 'alternate' ? 'unreadable' : 'frame_failed' });

  assert.equal(await readStreetClue(target, [cameras[1]], street.street, read, signal), null);
  const result = await checkStreetTargets([target], signal, () => readStreetClue(target, cameras, street.street, read, signal));
  assert.equal(result.has(target.number), false);
});

test('a timed out search leaves unattempted homes eligible for retry', async () => {
  const targets = ['14', '16', '18'].map((number) => ({ number }));
  const controller = new AbortController();
  const attempted = [];
  const result = await checkStreetTargets(targets, controller.signal, async ({ number }) => {
    attempted.push(number);
    if (number === '16') {
      controller.abort();
      controller.signal.throwIfAborted();
    }
    return { literal: number };
  });

  assert.deepEqual(attempted, ['14', '16']);
  assert.deepEqual([...result], [['14', { literal: '14' }]]);
});

test('a failed image request differs from a panorama with no image', async (t) => {
  const signal = new AbortController().signal;
  const fetch = t.mock.method(globalThis, 'fetch', async () => new Response(null, { status: 503 }));
  const url = 'https://example.test/street-image';

  assert.deepEqual(await readStreetFrame(url, street.street, signal), { status: 'frame_failed' });
  fetch.mock.mockImplementation(async () => new Response(null, { status: 404 }));
  assert.deepEqual(await readStreetFrame(url, street.street, signal), { status: 'frame_unavailable' });
});

test('estimates for distinct houses remain checked for overlap after a partial retry', () => {
  const views = [{ number: '14' }, { number: '16' }, { number: '18' }];
  const estimates = new Map([['14', { point }], ['18', { point: { ...point, lng: point.lng + .001 } }]]);
  assert.deepEqual([...distinctEntranceEstimates(views, estimates).keys()], ['14', '18']);

  estimates.set('16', { point: { ...point, lng: point.lng + .000001 } });
  assert.deepEqual([...distinctEntranceEstimates(views, estimates).keys()], ['18']);
});
