import { dispatchSurveyGoogle, readStreetFrame } from './addressApi.js';
import { alongView } from './doorSearch.js';
import { getGoogleKey, loadGoogleMaps, streetViewImageUrl } from './googleMaps.js';
import { distanceBetween, isOnFrontage, projectOnPath, roadSide } from './lineGeometry.js';

const STREET_SEARCH_RADIUS = 80;
const ROAD_TOLERANCE = 35;
const MAX_PANORAMAS = 13;
const FRONTAGE_VIEW_RANGE = 25;
const PLATE_FIELD_OF_VIEW = 28;

const coordinatesOf = ({ lng, lat }) => [lng, lat];
const interpolate = (from, to, fraction) => from.map((value, index) => value + (to[index] - value) * fraction);
const plateFrames = new WeakMap();

export function surveyPanorama(signal, service, request) {
  return dispatchSurveyGoogle(signal, () => service.getPanorama(request));
}

export function retainPlateFrame(reading, image, box) {
  if (image && box) plateFrames.set(reading, { image, box });
  return reading;
}

export function streetPlateFrame(reading) {
  return plateFrames.get(reading);
}

export function streetViewAim({ heading, pitch, fov }, [x, y]) {
  const scale = Math.tan(fov * Math.PI / 360);
  const horizontal = (x * 2 - 1) * scale;
  const vertical = (1 - y * 2) * scale * .75;
  const tilt = pitch * Math.PI / 180;
  const forward = Math.cos(tilt) - vertical * Math.sin(tilt);
  return {
    heading: (heading + Math.atan2(horizontal, forward) * 180 / Math.PI + 360) % 360,
    pitch: Math.atan2(Math.sin(tilt) + vertical * Math.cos(tilt), Math.hypot(horizontal, forward)) * 180 / Math.PI,
  };
}

export function bracketedStreetClues(paths, views, numbers) {
  const known = views.filter(({ houseNumber }) => /^\d+$/.test(houseNumber)).map(({ houseNumber, viewpoint }) => {
    const camera = coordinatesOf(viewpoint.point);
    return { number: Number(houseNumber), viewpoint, camera, frontage: alongView(camera, viewpoint.heading, 12) };
  }).sort((a, b) => a.number - b.number);
  return [...new Set(numbers)].flatMap((number) => {
    if (!/^\d+$/.test(number) || known.some((entry) => entry.number === Number(number))) return [];
    const sameParity = known.filter((entry) => (entry.number - Number(number)) % 2 === 0);
    const before = sameParity.findLast((entry) => entry.number < Number(number));
    const after = sameParity.find((entry) => entry.number > Number(number));
    if (!before || !after) return [];
    const sameRoad = paths.filter((path) => {
      const first = projectOnPath(before.frontage, path);
      const last = projectOnPath(after.frontage, path);
      if (!first || !last || !roadSide(first) || roadSide(first) !== roadSide(last)) return false;
      const spacing = 2 * Math.abs(first.along - last.along) / (after.number - before.number);
      return spacing >= 3 && spacing <= 18 && [before, after].every(({ camera }) => projectOnPath(camera, path).distance <= 8);
    });
    if (sameRoad.length !== 1) return [];
    const ratio = (Number(number) - before.number) / (after.number - before.number);
    const offset = Math.min(.22, 1 / (after.number - before.number));
    return [{ number, path: sameRoad[0], center: interpolate(before.camera, after.camera, ratio),
      aims: [ratio, ratio - offset, ratio + offset].map((part) => interpolate(before.frontage, after.frontage, part)),
      cameras: [before.viewpoint, after.viewpoint] }];
  }).slice(0, 3);
}

export async function readStreetClue(target, cameras, street, read, signal, { fov = PLATE_FIELD_OF_VIEW, pitch = -5, onRead } = {}) {
  const seen = new Set();
  let failure;
  for (const { pano, point } of cameras) {
    if (!pano || seen.has(pano) || !isOnFrontage(coordinatesOf(point), target.center, target.path)) continue;
    seen.add(pano);
    for (const [lng, lat] of target.aims) {
      const east = (lng - point.lng) * Math.cos(point.lat * Math.PI / 180);
      const heading = (Math.atan2(east, lat - point.lat) * 180 / Math.PI + 360) % 360;
      const pose = { pano, point, heading, pitch, fov };
      signal.throwIfAborted();
      let result;
      try {
        result = await read(pose, street, signal);
      } catch (error) {
        signal.throwIfAborted();
        failure = error;
        break;
      }
      if (result.status === 'unavailable') throw new Error('本机读号模型暂不可用。');
      if (result.status === 'frame_failed') {
        failure = new Error('街景照片暂时无法读取。');
        break;
      }
      if (result.status === 'frame_unavailable') break;
      const center = result.center;
      if (result.status !== 'read' || !result.literal
        || !result.detail?.startsWith('data:image/jpeg;base64,') || !Array.isArray(center)
        || center.length !== 2 || !center.every((value) => Number.isFinite(value) && value > 0 && value < 1)) continue;
      const reading = retainPlateFrame({ number: result.number, literal: result.literal, detail: result.detail,
        ...(result.reader ? { reader: result.reader } : {}),
        viewpoint: { pano, point, ...streetViewAim(pose, center), zoom: 1.5 } }, result.image, result.box);
      onRead?.(reading);
      if (result.number === target.number) return reading;
    }
  }
  if (failure) throw failure;
  return null;
}

export async function checkStreetTargets(targets, signal, check, batchSize = 1) {
  const completed = new Map();
  // A completed null means the target was checked and yielded no result.
  for (let index = 0; index < targets.length && !signal.aborted; index += batchSize) {
    const batch = targets.slice(index, index + batchSize);
    const outcomes = await Promise.allSettled(batch.map(async (target) => check(target)));
    for (const [position, outcome] of outcomes.entries()) {
      if (outcome.status === 'fulfilled') completed.set(batch[position].number, outcome.value);
    }
  }
  return completed;
}

export async function readAreaStreetPlates(targets, street, signal) {
  const key = getGoogleKey();
  if (!key) throw new Error('街景服务暂不可用。');
  const maps = await abortable(signal, () => loadGoogleMaps(key));
  const { StreetViewService, StreetViewSource } = await abortable(signal, () => maps.importLibrary('streetView'));
  const service = new StreetViewService();
  const read = (pose, name, abortSignal) => readStreetFrame(streetViewImageUrl(pose, key), name, abortSignal);
  return checkStreetTargets(targets, signal, async (target) => {
    const [lng, lat] = target.center;
    let lookupFailure;
    const ranked = await abortable(signal, () => surveyPanorama(signal, service, {
      location: { lng, lat }, radius: 14, preference: 'nearest', sources: [StreetViewSource.GOOGLE],
    })).catch((error) => {
      if (error?.code !== 'ZERO_RESULTS' && !/\bZERO_RESULTS\b/.test(error?.message ?? '')) lookupFailure = error;
      return null;
    });
    signal.throwIfAborted();
    const location = ranked?.data?.location;
    const nearest = location?.latLng && { pano: location.pano, point: location.latLng.toJSON() };
    const cameras = nearest ? [nearest, ...target.cameras] : target.cameras;
    const reading = await readStreetClue(target, cameras, street, read, signal);
    if (!reading && lookupFailure) throw lookupFailure;
    return reading;
  });
}

export function streetName(text = '') {
  return text.normalize('NFKC').trim().toLowerCase().replace(/^jln\.?\s+/, 'jalan ').replace(/\s+/g, ' ');
}

export function streetGeocodeRequest(street, { postcode, locality, city, state }) {
  return {
    address: [street, locality, city, state].join(', '),
    componentRestrictions: { country: 'MY', postalCode: postcode },
    region: 'my',
  };
}

export function googleStreetPoint(results, { street, paths }, postcode) {
  for (const result of results) {
    if (!result.types.includes('route')) continue;
    const component = (type) => result.address_components.find(({ types }) => types.includes(type));
    const postalCode = component('postal_code')?.long_name;
    if (component('country')?.short_name !== 'MY' || (postalCode && postalCode !== postcode)
        || streetName(component('route')?.long_name) !== streetName(street)) continue;
    const { lat, lng } = result.geometry.location.toJSON();
    if ([lng, lat].every(Number.isFinite) && paths.some((path) =>
      (projectOnPath([lng, lat], path)?.distance ?? Infinity) <= ROAD_TOLERANCE)) return { lng, lat };
  }
  return null;
}

export function matchesDoorLabel(location, street, number) {
  const label = (location.shortDescription || location.description || '').split(',')[0].normalize('NFKC').trim();
  const match = /^(?:no\.?\s*)?(\d{1,8}[a-z]?)\s+(.+)$/i.exec(label);
  return Boolean(match && match[1].toUpperCase() === number && streetName(match[2]) === streetName(street));
}

function houseSideHeading(point, { paths, references = [] }, number) {
  if (!/^\d+$/.test(number)) return undefined;
  const coordinates = [point.lng, point.lat];
  const projections = paths.map((path) => ({ path, station: projectOnPath(coordinates, path) }))
    .filter(({ station }) => station && station.distance <= 8)
    .sort((a, b) => a.station.distance - b.station.distance);
  const nearest = projections[0];
  if (!nearest) return undefined;

  const { path, station } = nearest;
  const landmarks = references.filter((reference) => /^\d+$/.test(reference.number)
    && Number(reference.number) % 2 === Number(number) % 2
    && distanceBetween(coordinates, reference.point) <= STREET_SEARCH_RADIUS)
    .map((reference) => projectOnPath(reference.point, path))
    .filter((projection) => projection && projection.distance >= 2);
  const side = landmarks.length ? roadSide(landmarks[0]) : 0;
  if (!side || landmarks.some((landmark) => roadSide(landmark) !== side)) return undefined;

  const [from, to] = path.slice(station.segment, station.segment + 2);
  const east = (to[0] - from[0]) * Math.cos(point.lat * Math.PI / 180);
  const roadHeading = Math.atan2(east, to[1] - from[1]) * 180 / Math.PI;
  // Angle slightly along the frontage towards the nearest observed number to keep doorways in view.
  const near = landmarks.sort((a, b) => Math.abs(a.along - station.along) - Math.abs(b.along - station.along))[0];
  const angle = side * 25 * Math.sign(near.along - station.along);
  return (roadHeading - side * 90 + angle + 360) % 360;
}

function frontagePose(location, frontage, station) {
  const { pano } = location;
  const point = location.latLng.toJSON();
  const camera = [point.lng, point.lat];
  const position = projectOnPath(camera, frontage.frontagePath);
  const sideways = Math.abs(position.along - station.along);
  const distance = distanceBetween(camera, frontage.coordinates);
  if (distance < 4 || distance > FRONTAGE_VIEW_RANGE || sideways > 18) return null;
  const [lng, lat] = frontage.coordinates;
  const east = (lng - point.lng) * Math.cos(point.lat * Math.PI / 180);
  const heading = (Math.atan2(east, lat - point.lat) * 180 / Math.PI + 360) % 360;
  const score = sideways * 2 + Math.abs(distance - 12) * .4 + position.distance * .5;
  return { score, viewpoint: { pano, point, heading, pitch: -3, zoom: distance < 9 ? .5 : .8, frontageId: frontage.id } };
}

export async function findDoorPanorama(service, start, candidate, number, signal, frontage) {
  const anchor = start.location.latLng.toJSON();
  const station = frontage && projectOnPath(frontage.roadPoint, frontage.frontagePath);
  const visited = new Set([start.location.pano]);
  let nearby = [start];
  let best;
  while (nearby.length) {
    signal.throwIfAborted();
    const onStreet = nearby.filter(({ location }) => {
      const point = location?.latLng?.toJSON();
      if (!point || !location.pano || distanceBetween([anchor.lng, anchor.lat], [point.lng, point.lat]) > STREET_SEARCH_RADIUS) {
        return false;
      }
      const camera = [point.lng, point.lat];
      return station ? isOnFrontage(camera, frontage.roadPoint, frontage.frontagePath)
        : candidate.paths.some((path) => (projectOnPath(camera, path)?.distance ?? Infinity) <= 8);
    });
    if (station) {
      for (const { location } of onStreet) {
        const pose = frontagePose(location, frontage, station);
        if (pose && (!best || pose.score < best.score)) best = pose;
      }
    } else {
      const match = onStreet.find(({ location }) => matchesDoorLabel(location, candidate.street, number));
      if (match) {
        const { pano, latLng } = match.location;
        const point = latLng.toJSON();
        return { pano, point, heading: houseSideHeading(point, candidate, number), pitch: 0, zoom: 0 };
      }
    }

    const links = onStreet.flatMap(({ links }) => links ?? []);
    const next = [];
    for (const { pano } of links) {
      if (visited.size >= MAX_PANORAMAS) break;
      if (!pano || visited.has(pano)) continue;
      visited.add(pano);
      next.push(pano);
    }
    nearby = (await abortable(signal, () => Promise.all(next.map(async (pano) => {
      try {
        return (await surveyPanorama(signal, service, { pano })).data;
      } catch {
        return null;
      }
    })))).filter(Boolean);
  }
  signal.throwIfAborted();
  return best?.viewpoint ?? null;
}

async function streetViewResult(maps, candidate, houseNumber, streetPoint, signal, frontage) {
  const { roadPoint, paths } = candidate;
  const suggestion = streetPoint && paths.map((path) => projectOnPath([streetPoint.lng, streetPoint.lat], path))
    .filter(Boolean).sort((a, b) => a.distance - b.distance)[0];
  // Start on the public street. The house number is only matched locally.
  const anchor = suggestion?.coordinates ?? roadPoint;
  if (!anchor) return null;
  const { StreetViewService, StreetViewSource } = await maps.importLibrary('streetView');
  signal.throwIfAborted();
  const service = new StreetViewService();
  const nearbyPanorama = ([lng, lat]) => surveyPanorama(signal, service, {
    location: { lng, lat }, radius: 24, preference: 'nearest', sources: [StreetViewSource.GOOGLE],
  });
  if (frontage) {
    try {
      const { data } = await nearbyPanorama(frontage.roadPoint);
      signal.throwIfAborted();
      if (data.location?.latLng && data.location.pano) {
        const viewpoint = await findDoorPanorama(service, data, candidate, houseNumber, signal, frontage);
        if (viewpoint) return { point: viewpoint.point, viewpoint };
      }
    } catch (error) {
      signal.throwIfAborted();
      if (error?.code !== 'ZERO_RESULTS') throw error;
    }
  }
  const { data } = await nearbyPanorama(anchor);
  const point = data.location?.latLng?.toJSON();
  if (!point || !paths.some((path) => isOnFrontage([point.lng, point.lat], anchor, path))) return null;
  const viewpoint = await findDoorPanorama(service, data, candidate, houseNumber, signal);
  return { point: viewpoint?.point ?? point, viewpoint };
}

export async function abortable(signal, lookup) {
  signal.throwIfAborted();
  let abort;
  try {
    return await Promise.race([Promise.resolve().then(() => {
      signal.throwIfAborted();
      return lookup();
    }), new Promise((_, reject) => {
      abort = () => reject(signal.reason);
      signal.addEventListener('abort', abort, { once: true });
    })]);
  } finally {
    signal.removeEventListener('abort', abort);
  }
}

export async function lookupGoogleStreet(candidate, scope, signal, anchor, frontage) {
  const key = getGoogleKey();
  if (!key) throw new Error('Missing Google Maps key');

  async function lookup() {
    const maps = await loadGoogleMaps(key);
    let streetPoint = anchor;
    if (!streetPoint) {
      try {
        const { Geocoder } = await maps.importLibrary('geocoding');
        signal.throwIfAborted();
        const { results } = await dispatchSurveyGoogle(signal, () => new Geocoder().geocode({
          ...streetGeocodeRequest(candidate.street, scope),
          fulfillOnZeroResults: true,
        }));
        streetPoint = googleStreetPoint(results, candidate, scope.postcode);
      } catch {
        signal.throwIfAborted();
      }
    }

    try {
      const result = await streetViewResult(maps, candidate, scope.houseNumber, streetPoint, signal, frontage);
      if (result) return result;
    } catch (error) {
      if (error?.code !== 'ZERO_RESULTS') throw error;
    }
    return streetPoint ? { point: streetPoint } : null;
  }

  return abortable(signal, lookup);
}

