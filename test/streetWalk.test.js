import assert from 'node:assert/strict';
import test from 'node:test';
import { alternatePlateCameras, confirmedOpticalReadings, corroboratedStreetDoor, createStreetWalk, readSuggestedEntranceWithVision,
  streetWalkOptions, walkAreaViews, walkReferences } from '../src/streetWalk.js';
import { doorEstimate } from '../src/doorSearch.js';
import { retainPlateFrame } from '../src/addressStreetSearch.js';

const xy = (east, north = 0) => [101 + east / 111_320, north / 111_320];
const point = (east, north = 0) => ({ lng: xy(east)[0], lat: xy(0, north)[1] });
const roof = (center, side = 1, width = 6) => [xy(center - width / 2, side * 5), xy(center + width / 2, side * 5),
  xy(center + width / 2, side * 14), xy(center - width / 2, side * 14), xy(center - width / 2, side * 5)];
const candidate = { point: xy(30), paths: [[xy(0), xy(78)]], junctions: [], buildings: [roof(24), roof(32), roof(40)] };
const read = (number, station, heading = 0, pitch = 0) => ({
  number, literal: number, viewpoint: { pano: `p${station}`, point: point(station), heading, pitch },
});
const bounds = { type: 'Feature', geometry: { type: 'Polygon', coordinates: [
  [xy(17, 1), xy(48, 1), xy(48, 18), xy(17, 18), xy(17, 1)],
] } };

test('search and selection infer the same single frontage for an unreadable house', () => {
  const readings = [read('12', 24), read('16', 40)];
  const address = doorEstimate(candidate, '14', [], walkReferences(candidate, readings));
  const row = walkAreaViews(candidate, readings, bounds);
  assert.equal(address.independentRange, true);
  assert.deepEqual(address.range, ['12', '16']);
  assert.deepEqual(row.find(({ houseNumber }) => houseNumber === '14')?.inferredPoint, address.preferred);
  assert.ok(row.every(({ verified }) => !verified));
});

test('an opposite-side bracket, junction, or shared roof leaves the result pending', () => {
  const readings = [read('12', 24), read('16', 40)];
  const cases = [
    [{ ...candidate, junctions: [xy(30)] }, readings],
    [{ ...candidate, buildings: [roof(32, 1, 28)] }, readings],
    [{ ...candidate, buildings: [roof(24), roof(32), roof(40, -1)] }, [readings[0], read('16', 40, 180)]],
  ];
  for (const [geometry, evidence] of cases) {
    assert.equal(doorEstimate(geometry, '14', [], walkReferences(geometry, evidence)).independentRange, false);
    assert.equal(walkAreaViews(geometry, evidence, bounds).some(({ houseNumber }) => houseNumber === '14'), false);
  }
});

test('check both sides for an address and the selected side for a row, without crossing a junction', () => {
  const narrow = { paths: candidate.paths, anchor: point(30), junctions: [xy(52)] };
  const address = streetWalkOptions(narrow).options;
  assert.deepEqual(address.slice(0, 2).map(({ side }) => side), [-1, 1]);
  assert.ok(address.every(({ station }) => station < 52.1));
  const row = streetWalkOptions({ ...narrow, areaCenter: point(30, 8) }).options;
  assert.ok(row.length && row.every(({ side }) => side === 1));
});

test('requires separate camera positions, consistent rays, and image correspondence for green', async () => {
  const fixtureFrame = (reading) => retainPlateFrame(reading, 'fixture-image', [.4, .4, .5, .5]);
  const first = fixtureFrame(read('14', 32));
  const second = fixtureFrame(read('14', 36, (360 + Math.atan2(-4, 5) * 180 / Math.PI) % 360));
  const verify = (reads, match = () => true) => corroboratedStreetDoor(candidate, reads, '14', undefined, match);
  const proof = await verify([first, second]);
  assert.ok(proof && Math.abs(proof.point.lat - xy(32, 5)[1]) < .000001);
  assert.equal(await verify([first, second], () => false), null);
  assert.equal(await verify([first, fixtureFrame({ ...second, viewpoint: { ...second.viewpoint, pano: first.viewpoint.pano } })]), null);
  assert.equal(await verify([first, fixtureFrame(read('14', 40))]), null);
  assert.equal(await verify([first, fixtureFrame({ ...second, number: '16', literal: '16' })]), null);
  assert.equal(await verify([first, fixtureFrame({ ...second, viewpoint: { ...second.viewpoint, pitch: -16 } })]), null);
  assert.equal(await verify([first, { ...second }]), null);
  const slopingWest = fixtureFrame(read('14', 26, Math.atan2(6, 5) * 180 / Math.PI, -5));
  const slopingEast = fixtureFrame(read('14', 38, 360 - Math.atan2(6, 5) * 180 / Math.PI, -15.35));
  assert.ok(await verify([slopingWest, slopingEast]));
});

test('two matching optical reads can support one camera without manufacturing a second position', () => {
  const candidate = { number: '14', literal: '14', detail: 'fixture' };
  const wide = { candidate, heading: 233, pitch: -9, pose: { pano: 'camera-a', point: point(36), fov: 22 } };
  const narrow = { ...wide, pose: { ...wide.pose, fov: 9 }, pitch: -12 };
  assert.equal(confirmedOpticalReadings([wide, narrow], '14').length, 1);
  assert.equal(confirmedOpticalReadings([wide, { ...narrow, candidate: null }], '14').length, 0);
  assert.equal(confirmedOpticalReadings([wide, { ...narrow, pose: { ...narrow.pose, pano: 'camera-b' } }], '14').length, 0);
  assert.equal(confirmedOpticalReadings([wide, narrow, { ...narrow, candidate: { ...candidate, number: '18' } }], '14').length, 0);
  assert.equal(confirmedOpticalReadings([wide, narrow, { ...narrow, candidate: null, conflict: true }], '14').length, 0);
});

test('replacement cameras are physical stops on the same road with usable parallax', () => {
  const start = { pano: 'start', point: point(30) };
  const stop = (pano, east, north) => ({ pano, point: point(east, north) });
  const stops = [start, stop('near-duplicate', 31), stop('oblique', 44), stop('front-on', 35),
    stop('same-spot', 35.5), stop('side-road', 36, 12), stop('far', 70)];
  assert.deepEqual(alternatePlateCameras(candidate.paths[0], start, xy(35, 8), stops).map(({ pano }) => pano),
    ['front-on', 'oblique']);
});

test('a conflicted first camera is excluded and two replacements can verify the same plate', async () => {
  const detail = 'data:image/jpeg;base64,fixture';
  const stops = [38, 30, 34, 26];
  const street = { ...candidate, street: 'Jalan Contoh 2', buildings: [roof(32, 1, 24)] };
  const original = { pano: '38', point: point(38), heading: 303.69 };
  class StreetViewService {
    async getPanorama({ pano, location }) {
      const station = pano ? +pano : [...stops].sort((a, b) => Math.abs(point(a).lng - location.lng) - Math.abs(point(b).lng - location.lng))[0];
      return { data: { location: { pano: String(station), latLng: { toJSON: () => point(station) } },
        links: stops.map((stop) => ({ pano: String(stop) })) } };
    }
  }
  const aimHistory = [];
  function fixtureReader(url) {
    const params = new URL(url).searchParams;
    const station = Number(params.get('pano'));
    const fov = Number(params.get('fov'));
    const heading = Number(params.get('heading')) * Math.PI / 180;
    const pitch = Number(params.get('pitch')) * Math.PI / 180;
    const right = (32 - station) * Math.cos(heading) - 4 * Math.sin(heading);
    const forward = (32 - station) * Math.sin(heading) + 4 * Math.cos(heading);
    const depth = forward * Math.cos(pitch) - Math.sin(pitch);
    const scale = Math.tan(fov * Math.PI / 360);
    const center = [.5 + right / (2 * depth * scale), .5 + (Math.cos(pitch) + forward * Math.sin(pitch)) / (1.5 * depth * scale)];
    aimHistory.push({ station, fov });
    if (station === 30 || center.some((value) => value <= 0 || value >= 1)) return { status: 'unreadable' };
    if (station === 38 && fov > 12) {
      return { status: 'unreadable', unconfirmed: '18-J2', unconfirmedNumbers: ['18', '14'], conflict: true, focus: center };
    }
    if (station === 38) return { status: 'unreadable', unconfirmed: '14-J2', conflict: true, focus: center };
    const box = [center[0] - .01, center[1] - .01, center[0] + .01, center[1] + .01];
    return { status: 'read', number: '14', literal: '14-J2', detail, center, box, image: String(station), reader: 'openai' };
  }
  const result = await readSuggestedEntranceWithVision(street, original, '14', new AbortController().signal, {
    getKey: () => 'fixture', loadMaps: async () => ({ importLibrary: async () => ({ StreetViewService, StreetViewSource: { GOOGLE: 'google' } }) }),
    readFrame: fixtureReader, matchPair: ([first, second]) => [first.image, second.image].sort().join() === '26,34',
  });
  assert.ok(aimHistory.some(({ station, fov }) => station === 38 && fov <= 12));
  assert.ok(result.views.some(({ conflict }) => conflict));
  assert.deepEqual(result.proof?.views.map(({ viewpoint }) => viewpoint.pano).sort(), ['26', '34']);
});

test('a stalled provider lookup releases the investigation on abort', { timeout: 1000 }, async () => {
  const controller = new AbortController();
  const { promise: providerStarted, resolve: announceProvider } = Promise.withResolvers();
  class StreetViewService {
    getPanorama() {
      announceProvider();
      return new Promise(() => {});
    }
  }
  const search = readSuggestedEntranceWithVision({ ...candidate, street: 'Jalan Contoh 2' },
    { pano: 'original', point: point(32), heading: 0 }, '14', controller.signal, {
      getKey: () => 'fixture', loadMaps: async () => ({ importLibrary: async () => ({ StreetViewService, StreetViewSource: { GOOGLE: 'google' } }) }),
      readFrame: () => ({ status: 'read', number: '14', literal: '14', detail: 'data:image/jpeg;base64,fixture', center: [.5, .5] }),
    });
  await providerStarted;
  controller.abort();
  assert.equal((await search).proof, undefined);
});

test('the initial street walk aborts SDK work without caching a late panorama', { timeout: 1000 }, async () => {
  const { promise: importStarted, resolve: announceImport } = Promise.withResolvers();
  const { promise: sdk, resolve: finishImport } = Promise.withResolvers();
  const { promise: panoramaStarted, resolve: announcePanorama } = Promise.withResolvers();
  const { promise: panorama, resolve: finishPanorama } = Promise.withResolvers();
  let lookups = 0;
  class StreetViewService {
    getPanorama() {
      if (++lookups === 1) {
        announcePanorama();
        return panorama;
      }
      return Promise.reject(new Error('ZERO_RESULTS'));
    }
  }
  const walk = createStreetWalk({ getKey: () => 'fixture', loadMaps: async () => ({ importLibrary: () => {
    announceImport();
    return sdk;
  } }) });
  const start = { kind: 'start', paths: candidate.paths, anchor: point(32), street: 'Jalan Contoh 2', references: [] };
  const view = { kind: 'view', view: 1 };
  const first = new AbortController();
  const initializing = walk.act(start, first.signal);
  await importStarted;
  first.abort();
  await assert.rejects(initializing, { name: 'AbortError' });
  finishImport({ StreetViewService, StreetViewSource: { GOOGLE: 'google' } });
  assert.equal((await walk.act(view, new AbortController().signal)).status, 'no_coverage');
  assert.equal((await walk.act(start, new AbortController().signal)).status, 'ready');
  const second = new AbortController();
  const reading = walk.act(view, second.signal);
  await panoramaStarted;
  second.abort();
  await assert.rejects(reading, { name: 'AbortError' });
  finishPanorama({ data: { location: { pano: 'late', latLng: { toJSON: () => point(32) } } } });
  assert.equal((await walk.act(view, new AbortController().signal)).status, 'no_coverage');
  assert.equal(lookups, 2);
});
