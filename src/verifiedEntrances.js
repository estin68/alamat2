import { HOUSE_NUMBER } from './addressApi.js';
import { streetName } from './addressStreetSearch.js';
import { distanceBetween, isOnFrontage, projectOnPath } from './lineGeometry.js';

const PREFIX = 'alamat.verified-entrance.v1.';
const SAME_GATE_METERS = 3;

function validPoint([lng, lat] = []) {
  return Number.isFinite(lng) && Math.abs(lng) <= 180 && Number.isFinite(lat) && Math.abs(lat) <= 90;
}

function validRecord(record) {
  const { street, number, coordinates, viewpoint } = record ?? {};
  return typeof street === 'string' && Boolean(street) && typeof number === 'string' && HOUSE_NUMBER.test(number)
    && Array.isArray(coordinates) && validPoint(coordinates)
    && validPoint([viewpoint?.point?.lng, viewpoint?.point?.lat])
    && [viewpoint.heading, viewpoint.pitch, viewpoint.zoom].every(Number.isFinite)
    && Math.abs(viewpoint.pitch) <= 90 && viewpoint.zoom >= 0
    && distanceBetween(coordinates, [viewpoint.point.lng, viewpoint.point.lat]) <= 50;
}

export function saveVerifiedEntrance({ street, number, coordinates, viewpoint }, previousKey, storage) {
  if (typeof street !== 'string' || !viewpoint) return null;
  const record = {
    street: streetName(street), number, coordinates,
    viewpoint: { point: viewpoint.point, heading: viewpoint.heading, pitch: viewpoint.pitch, zoom: viewpoint.zoom },
    savedAt: Date.now(),
  };
  if (!validRecord(record)) return null;
  const key = previousKey?.startsWith(PREFIX) ? previousKey : PREFIX + crypto.randomUUID();
  try {
    (storage ?? localStorage).setItem(key, JSON.stringify(record));
    return key;
  } catch {
    return null;
  }
}

export function forgetVerifiedEntrance(key, storage) {
  if (!key?.startsWith(PREFIX)) return;
  try {
    (storage ?? localStorage).removeItem(key);
  } catch {
    // Some browsers disable local storage.
  }
}

export function findVerifiedEntrance({ street, paths }, number, storage) {
  const matches = [];
  try {
    storage ??= localStorage;
    for (let index = 0; index < storage.length; index += 1) {
      const key = storage.key(index);
      if (!key?.startsWith(PREFIX)) continue;
      let record;
      try {
        record = JSON.parse(storage.getItem(key));
      } catch {
        continue;
      }
      if (!validRecord(record) || record.street !== streetName(street) || record.number !== number) continue;
      const { point } = record.viewpoint;
      if (!paths.some((path) => projectOnPath(record.coordinates, path)?.distance <= 35
          && isOnFrontage([point.lng, point.lat], record.coordinates, path))) continue;
      if (matches.some(({ coordinates }) => distanceBetween(coordinates, record.coordinates) > SAME_GATE_METERS)) return null;
      matches.push(record);
    }
  } catch {
    return null;
  }
  return matches.sort((a, b) => b.savedAt - a.savedAt)[0] ?? null;
}
