import { readStreetFrame, requestAddress, surveyTimeout } from './addressApi.js';
import { abortable, findDoorPanorama, readStreetClue, retainPlateFrame, streetName, streetPlateFrame, streetViewAim, surveyPanorama } from './addressStreetSearch.js';
import { containsPoint } from './area.js';
import { alongView, doorEstimate, reviewedDoorTarget, savedDoorViewProof } from './doorSearch.js';
import { getGoogleKey, loadGoogleMaps, streetViewImageUrl } from './googleMaps.js';
import { distanceBetween, isOnFrontage, projectOnPath, roadSide } from './lineGeometry.js';

const coord = ({ lng, lat }) => [lng, lat];
const distanceAlong = (path) => path.slice(1).reduce((length, point, i) => length + distanceBetween(path[i], point), 0);
const heading = ([lng, lat], [towardLng, towardLat]) =>
  (Math.atan2((towardLng - lng) * Math.cos(lat * Math.PI / 180), towardLat - lat) * 180 / Math.PI + 360) % 360;

function stationPoint(path, station) {
  let distance = station;
  for (let i = 1; i < path.length; i++) {
    const length = distanceBetween(path[i - 1], path[i]);
    if (length && (distance <= length || i === path.length - 1)) {
      const fraction = Math.min(1, distance / length);
      return path[i - 1].map((value, axis) => value + (path[i][axis] - value) * fraction);
    }
    distance -= length;
  }
  return path.at(-1);
}

export function streetWalkOptions({ paths, anchor, junctions = [], areaCenter, areaBounds }) {
  const route = paths.map((path) => ({ path, anchor: projectOnPath(coord(anchor), path) }))
    .filter((item) => item.anchor).sort((a, b) => a.anchor.distance - b.anchor.distance)[0];
  if (!route || route.anchor.distance > 40) return null;
  const { path } = route;
  const origin = route.anchor.along;
  const crossings = junctions.map((point) => projectOnPath(point, path)).filter((item) => item && item.distance <= 1.5);
  const lower = Math.max(0, origin - 80, ...crossings.filter(({ along }) => along < origin - 2).map(({ along }) => along));
  const upper = Math.min(distanceAlong(path), origin + 80, ...crossings.filter(({ along }) => along > origin + 2).map(({ along }) => along));
  const rowSide = areaCenter && roadSide(projectOnPath(coord(areaCenter), path));
  const sides = rowSide ? [rowSide] : [-1, 1];
  const offsets = [0, 6, -6, 3, -3, 9, -9, ...Array.from({ length: 12 }, (_, i) => [12 + i * 6, -12 - i * 6]).flat()];
  let stations = offsets.map((offset) => origin + offset);
  if (areaBounds) {
    const [west, south, east, north] = areaBounds;
    const limits = [[west,south], [west,north], [east,south], [east,north]].map((point) => projectOnPath(point, path).along);
    stations = stations.filter((station) => station >= Math.min(...limits) - 18 && station <= Math.max(...limits) + 18);
  }
  const options = stations.filter((station) => station >= lower && station <= upper)
    .flatMap((station) => sides.map((side) => ({ station, side }))).map((option, index) => ({ ...option, view: index + 1 }));
  return { path, options, origin, lower, upper };
}

export function createStreetWalk({ getKey = getGoogleKey, loadMaps = loadGoogleMaps, readFrame = readStreetFrame } = {}) {
  let scope;
  let service;
  let apiKey;
  let googleSource;
  let geometry;
  const stops = new Map();
  const visited = new Set();
  const readings = new Map();
  const nearest = async ([lng, lat], signal) => (await abortable(signal, () => surveyPanorama(signal, service, {
    location: { lng, lat }, radius: 15, preference: 'nearest', sources: [googleSource],
  }))).data;

  function onStreet(location, station) {
    if (!location?.pano || !location.latLng) return false;
    const name = (location.shortDescription ?? '').split(',')[0].replace(/^\s*(?:No\.?\s*)?\d+[A-Z]?(?:-J\d+)?\s+/i, '');
    const wrongStreet = /^(jalan|jln\.?|lorong|persiaran)\s/i.test(name) && streetName(name) !== streetName(scope.street);
    const camera = projectOnPath(coord(location.latLng.toJSON()), scope.path);
    return camera && !wrongStreet && camera.distance <= 8 && camera.along >= scope.lower - 2
      && camera.along <= scope.upper + 2 && Math.abs(camera.along - station) <= 20;
  }

  async function alternateCamera(first, station, aim, signal) {
    const position = coord(first.latLng.toJSON());
    const along = projectOnPath(position, scope.path).along;
    const neighbors = [along - 8, along + 8].filter((value) => value >= scope.lower && value <= scope.upper);
    const results = await Promise.allSettled(neighbors.map((value) => nearest(stationPoint(scope.path, value), signal)));
    signal.throwIfAborted();
    return results.flatMap(({ status, value }) => {
      const location = value?.location;
      if (status !== 'fulfilled' || !onStreet(location, station) || location.pano === first.pano) return [];
      const alternate = coord(location.latLng.toJSON());
      const baseline = distanceBetween(position, alternate);
      return baseline >= 3 && baseline <= 22 ? [{ location, distance: distanceBetween(alternate, aim) }] : [];
    }).sort((a, b) => a.distance - b.distance)[0]?.location;
  }

  async function act(action, signal) {
    signal.throwIfAborted();
    if (action.kind === 'start') {
      const key = getKey();
      if (!key) return { status: 'unavailable' };
      const options = streetWalkOptions(action);
      if (!options?.options.length) return { status: 'no_coverage' };
      const { StreetViewService, StreetViewSource } = await abortable(signal, async () => (await loadMaps(key)).importLibrary('streetView'));
      signal.throwIfAborted();
      service = new StreetViewService();
      apiKey = key;
      scope = options;
      googleSource = StreetViewSource.GOOGLE;
      scope.street = action.street;
      geometry = { ...action, point: coord(action.anchor) };
      // A labeled panorama is a camera hint. It goes through the same blind reader as any other view.
      if (action.number && !action.areaCenter) {
        const hintSignal = surveyTimeout(signal, 3200);
        try {
          const first = await nearest(stationPoint(scope.path, scope.origin), hintSignal);
          const result = await findDoorPanorama(service, first,
            { paths: [scope.path], street: action.street, references: action.cameraReferences }, action.number, hintSignal);
          hintSignal.throwIfAborted();
          const station = result && projectOnPath(coord(result.point), scope.path);
          if (station && station.along >= scope.lower && station.along <= scope.upper) {
            const options = scope.options.filter((entry) => Math.abs(entry.station - station.along) > 1);
            const suggestedSide = Number.isFinite(result.heading)
              ? roadSide(projectOnPath(alongView(coord(result.point), result.heading, 10), scope.path)) : 0;
            const suggested = suggestedSide ? [0, -12, 12].map((offset) => ({ station: station.along, side: suggestedSide,
              bearing: (result.heading + offset + 360) % 360, zoomed: offset !== 0 })) : [];
            const opposite = suggestedSide ? [-suggestedSide] : [-1, 1];
            scope.options = [...suggested, ...opposite.map((side) => ({ station: station.along, side })), ...options]
              .map((option, index) => ({ ...option, view: index + 1 }));
            stops.set(station.along, { pano: result.pano, latLng: { toJSON: () => result.point } });
            scope.origin = station.along;
          }
        } catch {
          signal.throwIfAborted();
        }
      }
      signal.throwIfAborted();
      const knownNeighbors = geometry.references.flatMap(({ number, point, source }) => {
        if (source !== 'verified' && source !== 'facade') return [];
        const position = projectOnPath(point, scope.path);
        return position && position.along >= scope.lower && position.along <= scope.upper && roadSide(position)
          ? [{ status: 'read', number, literal: number, pano: 'registry', station: position.along, side: roadSide(position) }] : [];
      });
      return { status: 'ready', options: scope.options, origin: scope.origin, knownNeighbors: knownNeighbors.slice(0, 16) };
    }
    if (action.kind === 'bracket') {
      if (!geometry) return { status: 'needs_neighbors' };
      const reads = [...readings.values()];
      const references = [...geometry.references, ...walkReferences(geometry, reads)];
      const estimate = doorEstimate(geometry, action.number, [], references);
      return { status: estimate?.independentRange ? 'unique' : estimate?.range ? 'ambiguous' : 'needs_neighbors' };
    }
    if (action.kind === 'verify') {
      return { status: await corroboratedStreetDoor(geometry, [...readings.values()], action.number, signal) ? 'corroborated' : 'needs_views' };
    }
    const option = scope?.options[action.view - 1];
    if (!option || !service) return { status: 'no_coverage' };
    const { station, side } = option;
    const { path, street } = scope;
    const location = stationPoint(path, station);
    if (!stops.has(station)) {
      try {
        const { location: stop } = await nearest(location, signal);
        signal.throwIfAborted();
        stops.set(station, onStreet(stop, station) ? stop : null);
      } catch (error) {
        signal.throwIfAborted();
        if (error?.code !== 'ZERO_RESULTS' && !/\bZERO_RESULTS\b/.test(error?.message ?? '')) return { status: 'frame_failed' };
        stops.set(station, null);
      }
    }
    signal.throwIfAborted();
    let stop = stops.get(station);
    if (!stop) return { status: 'no_coverage' };
    const segment = projectOnPath(location, path).segment;
    const travel = heading(path[segment], path[segment + 1]);
    const front = Number.isFinite(option.bearing) ? alongView(coord(stop.latLng.toJSON()), option.bearing, 10)
      : alongView(location, travel - side * 90, 10);
    const key = `${action.view}:${Number(action.enlarge)}`;
    const previous = readings.get(`${action.view}:0`);
    const linkedFront = previous && reviewedDoorTarget(geometry, previous.viewpoint);
    const aimPoint = linkedFront ? coord(linkedFront.point)
      : previous ? alongView(coord(previous.viewpoint.point), previous.viewpoint.heading, 9) : front;
    if (action.enlarge) stop = await alternateCamera(stop, station, aimPoint, signal) ?? stop;
    const point = stop.latLng.toJSON();
    const camera = coord(point);
    const aimedAgain = previous?.viewpoint.pano === stop.pano;
    const pose = { pano: stop.pano, point, heading: aimedAgain ? previous.viewpoint.heading : heading(camera, aimPoint),
      pitch: aimedAgain ? previous.viewpoint.pitch : -6, fov: action.enlarge || option.zoomed ? 20 : 42 };
    const identity = `${pose.pano}:${Math.round(pose.heading / 6) % 60}:${pose.fov}`;
    if (visited.has(identity)) return { status: 'duplicate' };
    const result = await abortable(signal, () => readFrame(streetViewImageUrl(pose, apiKey), street, signal, {
      enhance: action.enlarge || option.zoomed, retainFrame: true,
    }));
    signal.throwIfAborted();
    visited.add(identity);
    if (result.status !== 'read') return { status: result.status === 'frame_unavailable' ? 'no_coverage' : result.status };
    const { number, literal, detail, center } = result;
    if (!detail?.startsWith('data:image/jpeg;base64,') || center?.length !== 2
      || !center.every((value) => Number.isFinite(value) && value > 0 && value < 1)) return { status: 'unreadable' };
    const angles = streetViewAim(pose, center);
    const aim = angles.heading;
    const ray = projectOnPath(alongView(camera, aim, distanceBetween(camera, aimPoint)), path);
    if (!ray || roadSide(ray) !== side) return { status: 'unreadable' };
    const reading = retainPlateFrame({ number, literal, detail, viewpoint: { pano: pose.pano, point, ...angles, zoom: 1.5 } },
      result.image, result.box);
    readings.set(key, reading);
    return { status: 'read', number, literal, pano: pose.pano, station: ray.along, side };
  }
  return { act, readings: (views) => views.flatMap(({ view, enlarged, status }) => status === 'read'
    ? readings.get(`${view}:${Number(enlarged)}`) ?? [] : []) };
}

export function walkReferences(candidate, reads) {
  const observations = reads.flatMap((reading) => {
    const frontage = reviewedDoorTarget(candidate, reading.viewpoint);
    return frontage ? [{ number: reading.number, point: coord(frontage.point), roof: JSON.stringify(frontage.footprint) }] : [];
  });
  return observations.filter((item, index) => !observations.slice(0, index).some((other) => other.number === item.number)
    && !observations.some((other) => item !== other && (other.number === item.number
      ? other.roof !== item.roof : other.roof === item.roof)))
    .map(({ number, point }) => ({ number, point, source: 'street_read' }));
}

function rayIntersection(first, second) {
  const direction = ({ heading }) => [Math.sin(heading * Math.PI / 180), Math.cos(heading * Math.PI / 180)];
  const cross = ([a, b], [x, y]) => a * y - b * x;
  const [lng, lat] = coord(first.point);
  const delta = [(second.point.lng - lng) * 111_320 * Math.cos(lat * Math.PI / 180), (second.point.lat - lat) * 111_320];
  const a = direction(first);
  const b = direction(second);
  const angle = cross(a, b);
  if (Math.abs(angle) < Math.sin(Math.PI / 12)) return null;
  const depths = [cross(delta, b) / angle, cross(delta, a) / angle];
  if (!depths.every((depth) => depth >= 2.5 && depth <= 26)) return null;
  const rises = [first, second].map(({ pitch }, index) => depths[index] * Math.tan(pitch * Math.PI / 180));
  // Panorama elevations are unavailable. Allow camera height to differ across a road grade.
  const heightTolerance = 1 + .18 * Math.hypot(...delta);
  return Math.abs(rises[0] - rises[1]) <= heightTolerance ? alongView([lng, lat], first.heading, depths[0]) : null;
}

export async function corroboratedStreetDoor(candidate, reads, number, signal, matchPair = matchStreetPlate) {
  if (!candidate) return null;
  const views = reads.filter((item) => item.number === number).map((reading) => ({
    reading, frontage: reviewedDoorTarget(candidate, reading.viewpoint),
  })).filter(({ frontage }) => frontage);
  if (new Set(views.map(({ frontage }) => JSON.stringify(frontage.footprint))).size !== 1) return null;
  const pairs = [];
  for (const [index, { reading, frontage }] of views.entries()) {
    const first = reading.viewpoint;
    for (const { reading: other } of views.slice(index + 1)) {
      const second = other.viewpoint;
      if (first.pano === second.pano || reading.literal !== other.literal
        || distanceBetween(coord(first.point), coord(second.point)) < 3) continue;
      const point = rayIntersection(first, second);
      if (!point) continue;
      const rings = frontage.footprint.coordinates;
      const wall = projectOnPath(point, rings[0]);
      const street = candidate.paths.map((path) => projectOnPath(point, path)).filter(Boolean)
        .sort((a, b) => a.distance - b.distance)[0];
      if (!wall || !street || street.distance < 2 || street.distance > 22) continue;
      const inRoof = containsPoint(point, { geometry: frontage.footprint });
      if (wall.distance > (inRoof ? 1 : 7)) continue;
      const competing = (candidate.buildings ?? []).some((ring) => {
        if (JSON.stringify(ring) === JSON.stringify(rings[0])) return false;
        const distance = projectOnPath(point, ring)?.distance;
        return Number.isFinite(distance) && distance < wall.distance + 1;
      });
      if (competing) continue;
      pairs.push({ point, reading, other, footprint: frontage.footprint });
    }
  }
  const confirmed = (await Promise.all(pairs.map(async (pair) => {
    const frames = [streetPlateFrame(pair.reading), streetPlateFrame(pair.other)];
    return frames.every(Boolean) && await matchPair(frames, signal) ? pair : null;
  }))).filter(Boolean);
  signal?.throwIfAborted();
  const first = confirmed[0];
  if (!first || confirmed.some((pair) => distanceBetween(pair.point, first.point) > 1.8)) return null;
  return { point: { lng: first.point[0], lat: first.point[1] }, footprint: first.footprint, views: [first.reading, first.other] };
}

async function matchStreetPlate(frames, signal) {
  try {
    return (await requestAddress('match-street-plate', { frames }, signal)).status === 'matched';
  } catch {
    return false;
  }
}

export function confirmedOpticalReadings(clues, number) {
  const byCamera = new Map();
  for (const clue of clues) {
    if (clue.candidate?.number !== number) continue;
    const list = byCamera.get(clue.pose.pano) ?? [];
    list.push(clue);
    byCamera.set(clue.pose.pano, list);
  }
  return [...byCamera.values()].flatMap((views) => {
    const magnified = views.find(({ pose, heading, pitch, candidate }) => pose.fov <= 12
      && views.some((other) => other.pose.fov >= 18 && other.candidate.literal === candidate.literal
        && Math.abs((other.heading - heading + 540) % 360 - 180) <= 3.5 && Math.abs(other.pitch - pitch) <= 4));
    if (!magnified || hasConflictingPlate(clues, { pano: magnified.pose.pano, heading: magnified.heading, pitch: magnified.pitch }, number)) return [];
    const { candidate, pose, heading, pitch } = magnified;
    const frame = streetPlateFrame(candidate);
    return [retainPlateFrame({ ...candidate, reader: 'openai', viewpoint: { pano: pose.pano, point: pose.point, heading, pitch, zoom: 1.5 } },
      frame?.image, frame?.box)];
  });
}

const headingDifference = (first, second) => Math.abs((first - second + 540) % 360 - 180);

function hasConflictingPlate(clues, reading, number) {
  return clues.some((clue) => clue.pose.pano === reading.pano
    && (clue.conflict || (clue.pose.fov <= 12 && clue.candidate && clue.candidate.number !== number))
    && headingDifference(clue.heading, reading.heading) <= 3.5 && Math.abs(clue.pitch - reading.pitch) <= 4);
}

export function alternatePlateCameras(path, origin, aim, stops) {
  const camera = coord(origin.point);
  const station = projectOnPath(aim, path);
  const unique = new Map();
  for (const stop of stops) {
    if (!stop?.pano || stop.pano === origin.pano || unique.has(stop.pano)) continue;
    const point = coord(stop.point);
    if ([...unique.values()].some((other) => distanceBetween(coord(other.stop.point), point) < 1.5)) continue;
    const distance = distanceBetween(point, aim);
    const position = projectOnPath(point, path);
    if (!isOnFrontage(point, camera, path) || distance < 3 || distance > 24
      || distanceBetween(camera, point) < 3 || headingDifference(heading(point, aim), heading(camera, aim)) < 15) continue;
    // Prefer a short, near-frontal view, with enough angular separation to triangulate.
    const score = Math.abs(position.along - station.along) * .8 + distance;
    unique.set(stop.pano, { stop, score });
  }
  return [...unique.values()].sort((first, second) => first.score - second.score).map(({ stop }) => stop);
}

async function nearbyPlateCameras(provider, source, origin, path, station, signal) {
  const sample = [-22, -16, -11, -6, 6, 11, 16, 22].map((offset) => station + offset)
    .filter((value) => value >= 0 && value <= distanceAlong(path));
  const dataOf = (request) => surveyPanorama(signal, provider, request).then(({ data }) => data).catch(() => null);
  const [start, ...samples] = await abortable(signal, () => Promise.all([dataOf({ pano: origin.pano }), ...sample.map((value) => {
    const [lng, lat] = stationPoint(path, value);
    return dataOf({ location: { lng, lat }, radius: 9, preference: 'nearest', sources: [source] });
  })]));
  const loaded = new Set([origin.pano, ...samples.map((item) => item?.location?.pano)]);
  const byLink = [...new Set([start, ...samples].flatMap((item) => (item?.links ?? []).map(({ pano }) => pano)))];
  const newLinks = byLink.filter((pano) => pano && !loaded.has(pano)).slice(0, 8);
  const linked = await abortable(signal, () => Promise.all(newLinks.map((pano) => dataOf({ pano }))));
  return [...samples, ...linked].flatMap((item) => {
    const { pano, latLng } = item?.location ?? {};
    return pano && latLng ? [{ pano, point: latLng.toJSON() }] : [];
  });
}

export async function checkSuggestedEntrance(candidate, viewpoint, number, signal) {
  const key = getGoogleKey();
  const camera = coord(viewpoint.point);
  const aligned = candidate.paths.map((path) => ({ path, projection: projectOnPath(camera, path) }))
    .filter(({ projection }) => projection && projection.distance <= 8)
    .sort((a, b) => a.projection.distance - b.projection.distance)[0];
  if (!key || !aligned || !viewpoint.pano) return [];
  const { path, projection } = aligned;
  const read = (pose, street, abort) => readStreetFrame(streetViewImageUrl(pose, key), street, abort, { enhance: true, retainFrame: true });
  const aims = [-11, 0, 11, -23, 23].map((offset) => alongView(camera, viewpoint.heading + offset, 10));
  const query = { number, path, center: camera, aims };
  const first = await readStreetClue(query, [viewpoint], candidate.street, read, signal, { fov: 18, pitch: -6 });
  if (!first || signal.aborted) return first ? [first] : [];

  try {
    const { StreetViewService, StreetViewSource } = await abortable(signal, async () => (await loadGoogleMaps(key)).importLibrary('streetView'));
    const provider = new StreetViewService();
    const neighbors = [-7, 7, -14, 14].map((offset) => projection.along + offset)
      .filter((station) => station > 0 && station < distanceAlong(path));
    const candidates = await abortable(signal, () => Promise.allSettled(neighbors.map(async (station) => {
      const [lng, lat] = stationPoint(path, station);
      const { data } = await surveyPanorama(signal, provider, { location: { lng, lat }, radius: 10, sources: [StreetViewSource.GOOGLE] });
      const location = data.location;
      return { pano: location.pano, point: location.latLng.toJSON() };
    })));
    const cameras = candidates.flatMap(({ status, value }) => status === 'fulfilled' && value.pano !== viewpoint.pano
      && distanceBetween(camera, coord(value.point)) >= 3 ? [value] : []);
    const target = reviewedDoorTarget(candidate, first.viewpoint);
    const points = target ? [coord(target.point)] : [8, 12].map((distance) => alongView(camera, first.viewpoint.heading, distance));
    const second = await readStreetClue({ ...query, aims: points }, cameras, candidate.street, read, signal, { fov: 20, pitch: -6 });
    return second ? [first, second] : [first];
  } catch {
    return [first];
  }
}

export async function readSuggestedEntranceWithVision(candidate, viewpoint, number, signal, {
  getKey = getGoogleKey, loadMaps = loadGoogleMaps, readFrame = readStreetFrame, matchPair = matchStreetPlate,
} = {}) {
  const key = getKey();
  const camera = coord(viewpoint.point);
  const aligned = candidate.paths.map((path) => ({ path, projection: projectOnPath(camera, path) }))
    .filter(({ projection }) => projection && projection.distance <= 8)
    .sort((a, b) => a.projection.distance - b.projection.distance)[0];
  if (!key || !aligned || !viewpoint.pano) return { readings: [], views: [] };
  const { path, projection } = aligned;
  const readings = [];
  const views = [];
  const focusClues = [];
  const cameraIds = new Map();
  const comparedFrames = new WeakMap();
  function matchOnce(frames, abort) {
    const [first, second] = frames;
    const compared = comparedFrames.get(first) ?? new WeakMap();
    comparedFrames.set(first, compared);
    if (!compared.has(second)) compared.set(second, matchPair(frames, abort));
    return compared.get(second);
  }
  const read = async (pose, street, abort) => {
    if (!cameraIds.has(pose.pano)) cameraIds.set(pose.pano, cameraIds.size + 1);
    const record = { view: `vision-${views.length + 1}`, camera: cameraIds.get(pose.pano),
      enlarged: pose.fov <= 12, reader: 'openai', heading: Math.round(pose.heading), readings: [] };
    views.push(record);
    const result = await abortable(abort, () => readFrame(streetViewImageUrl(pose, key), street, abort, {
      vision: true, enhance: pose.fov <= 12, retainFrame: true,
    }));
    abort.throwIfAborted();
    record.status = result.status;
    record.viewImage = result.viewImage;
    record.detail = result.detail ?? result.focusDetail;
    record.unconfirmed = result.unconfirmed;
    record.conflict = result.conflict;
    const confirmed = result.status === 'read';
    const center = confirmed ? result.center : result.focus;
    if (center?.length === 2 && center.every((value) => Number.isFinite(value) && value > 0 && value < 1)) {
      const observed = confirmed ? result : result.physicalCandidate;
      const candidate = observed && retainPlateFrame({ number: observed.number, literal: observed.literal, detail: observed.detail },
        result.image, observed.box);
      const numbers = candidate ? [candidate.number] : result.unconfirmedNumbers ?? [];
      focusClues.push({ numbers, candidate, conflict: result.conflict,
        pose, ...streetViewAim(pose, center) });
    }
    if (confirmed) record.readings = [result.literal];
    return result;
  };
  const options = { fov: 24, pitch: -6, onRead: (reading) => readings.push(reading) };
  async function shoot(pose, expected, aim, { fov = options.fov, pitch = options.pitch } = {}) {
    const target = { number: expected, path, center: camera, aims: [aim] };
    return readStreetClue(target, [pose], candidate.street, read, signal, { ...options, fov, pitch });
  }

  function revisit(pose, yaw, pitch, fov = 9) {
    return shoot(pose, number, alongView(coord(pose.point), yaw, 10), { fov, pitch });
  }

  function readingsFromCamera(pano) {
    const confirmed = readings.filter(({ number: observed, viewpoint }) => observed === number && viewpoint.pano === pano);
    const optical = confirmedOpticalReadings(focusClues.filter(({ pose }) => pose.pano === pano), number);
    return confirmed.length ? confirmed : optical;
  }

  function consistentCameraReadings(pano) {
    return readingsFromCamera(pano).filter(({ viewpoint }) => !hasConflictingPlate(focusClues, viewpoint, number));
  }

  async function focusCamera(pose, yaw, pitch, clue) {
    const checked = await revisit(pose, clue?.heading ?? yaw, clue?.pitch ?? pitch);
    const zoom = focusClues.findLast((item) => item.pose.pano === pose.pano && item.pose.fov <= 12);
    if (!checked && (zoom || clue)) {
      const mark = zoom ?? clue;
      await revisit(pose, mark.heading, mark.pitch - 2, 7);
    }
  }

  try {
    const { StreetViewService, StreetViewSource } = await abortable(signal, async () => (await loadMaps(key)).importLibrary('streetView'));
    const provider = new StreetViewService();
    const sweeps = [-11, 0, 11].map((offset) => shoot(viewpoint, number, alongView(camera, viewpoint.heading + offset, 10)));
    const attempts = await Promise.allSettled(sweeps);
    const first = attempts.find(({ status, value }) => status === 'fulfilled' && value)?.value;
    const primary = focusClues.find((clue) => clue.numbers.includes(number));
    signal.throwIfAborted();

    const anchor = first?.viewpoint ?? primary;
    if (anchor) {
      const frontage = reviewedDoorTarget(candidate, { point: viewpoint.point, heading: anchor.heading });
      const depth = frontage ? Math.max(6, Math.min(12, distanceBetween(camera, coord(frontage.point)) - 2)) : 9;
      const aim = alongView(camera, anchor.heading, depth);
      const heightOffset = depth * Math.tan(anchor.pitch * Math.PI / 180);
      const primaryCheck = focusCamera(viewpoint, anchor.heading, anchor.pitch, primary).catch(() => null);
      const stops = await nearbyPlateCameras(provider, StreetViewSource.GOOGLE, viewpoint, path, projection.along, signal);
      signal.throwIfAborted();
      const possible = alternatePlateCameras(path, viewpoint, aim, stops).slice(0, 5);
      const checkedCameras = new Set([viewpoint.pano]);
      for (let index = 0; index < possible.length && !signal.aborted; index += 2) {
        const batch = possible.slice(index, index + 2);
        await Promise.allSettled(batch.map(async (pose) => {
          const yaw = heading(coord(pose.point), aim);
          const pitch = Math.atan2(heightOffset, distanceBetween(coord(pose.point), aim)) * 180 / Math.PI;
          await revisit(pose, yaw, pitch, 22);
          const clue = focusClues.findLast((item) => item.pose.pano === pose.pano && item.pose.fov === 22);
          // The wider view can locate a plaque even when it cannot read the digits reliably.
          // A conflict after zooming is resolved at another panorama, never by counting this camera twice.
          await focusCamera(pose, yaw, pitch, clue);
        }));
        await primaryCheck;
        batch.forEach(({ pano }) => checkedCameras.add(pano));
        const proof = await corroboratedStreetDoor(candidate, [...checkedCameras].flatMap(consistentCameraReadings), number, signal, matchOnce);
        if (proof) return { readings: proof.views, views, proof };
      }
      // Keep one supported target observation when all replacement cameras lack matching evidence.
      await primaryCheck;
      const keptTarget = [...checkedCameras].flatMap(consistentCameraReadings)[0];
      if (keptTarget) return { readings: [...readings.filter((reading) => reading.number !== number
        && !hasConflictingPlate(focusClues, reading.viewpoint, reading.number)), keptTarget], views };
      for (let index = readings.length - 1; index >= 0; index--) {
        if (readings[index].number === number) readings.splice(index, 1);
      }
    }
    if (!readings.some((entry) => entry.number === number) && /^\d+$/.test(number) && Number(number) > 2) {
      const { data: start } = await abortable(signal, () => surveyPanorama(signal, provider, { pano: viewpoint.pano }));
      await Promise.allSettled([-2, 2].map(async (offset) => {
        const adjacent = String(Number(number) + offset);
        const reference = await findDoorPanorama(provider, start, candidate, adjacent, signal);
        if (!reference || !Number.isFinite(reference.heading)) return;
        await shoot(reference, adjacent, alongView(coord(reference.point), reference.heading, 10), { fov: 36 });
      }));
    }
  } catch {
    // A partial result can still supply evidence when a provider call times out.
  }
  const usable = readings.filter((reading) => !hasConflictingPlate(focusClues, reading.viewpoint, reading.number));
  const target = usable.find((reading) => reading.number === number);
  return { readings: usable.filter((reading) => reading.number !== number || reading === target), views };
}

export function walkAreaViews(candidate, reads, selection, references = []) {
  const views = [...new Set(reads.map(({ number }) => number))].flatMap((number) => {
    const reading = reads.find((item) => item.number === number);
    return savedDoorViewProof(candidate, number, { streetRead: reading }, selection) ?? [];
  });
  const observed = walkReferences(candidate, reads);
  for (const { number } of observed) {
    if (!/^\d+$/.test(number)) continue;
    const between = String(Number(number) + 2);
    if (!observed.some((item) => item.number === String(Number(number) + 4)) || reads.some((item) => item.number === between)) continue;
    const estimate = doorEstimate(candidate, between, [], [...references, ...observed]);
    if (!estimate?.independentRange || !estimate.suggestedFrontage) continue;
    const neighbor = reads.find((item) => item.number === number);
    const { coordinates } = estimate.suggestedFrontage;
    const viewpoint = { ...neighbor.viewpoint, heading: heading(coord(neighbor.viewpoint.point), coordinates) };
    const inferred = savedDoorViewProof(candidate, between, { streetRead: { viewpoint } }, selection);
    if (inferred) views.push({ ...inferred, streetRead: undefined, inferredRange: estimate.range, inferredPoint: estimate.preferred });
  }
  return views;
}
