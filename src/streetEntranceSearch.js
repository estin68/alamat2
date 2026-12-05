import { dispatchSurveyGoogle, fetchStreetImage, requestAddress } from './addressApi.js';
import { checkStreetTargets } from './addressStreetSearch.js';
import { containsPoint } from './area.js';
import { alongView } from './doorSearch.js';
import { getGoogleKey, streetViewImageUrl, streetViewMetadataUrl } from './googleMaps.js';
import { distanceBetween, isOnFrontage, projectOnPath, roadSide } from './lineGeometry.js';

const coordinates = ({ lng, lat }) => [lng, lat];

function bearing([fromLng, fromLat], [lng, lat]) {
  const east = (lng - fromLng) * Math.cos(fromLat * Math.PI / 180);
  return (Math.atan2(east, lat - fromLat) * 180 / Math.PI + 360) % 360;
}

export function entranceInSelection(estimate, view, road, selection) {
  const { point } = estimate;
  if (estimate.status !== 'estimated' || ![point?.lng, point?.lat].every(Number.isFinite)) return false;
  const entrance = coordinates(point);
  const camera = coordinates(view.viewpoint.point);
  const distance = distanceBetween(camera, entrance);
  if (distance < 2.5 || distance > 22) return false;
  const onRoad = projectOnPath(entrance, road);
  const facing = projectOnPath(alongView(camera, view.viewpoint.heading, 12), road);
  const side = facing && roadSide(facing);
  if (!onRoad || !side || onRoad.distance < 2 || onRoad.distance > 20 || roadSide(onRoad) !== side) return false;
  // For a shallow selection, the facade can sit just outside the roof outline the user drew.
  return containsPoint(entrance, selection) || projectOnPath(entrance, selection.geometry.coordinates[0])?.distance <= 4;
}

async function estimateForView(view, road, selection, key, signal) {
  const first = view.viewpoint;
  const start = coordinates(first.point);
  const station = projectOnPath(start, road);
  if (!station || station.distance > 8) return null;
  const travel = bearing(road[station.segment], road[station.segment + 1]);
  async function neighbor(offset) {
    const [lng, lat] = alongView(start, travel, offset);
    signal.throwIfAborted();
    const response = await dispatchSurveyGoogle(signal, () => fetch(streetViewMetadataUrl({ lng, lat }, key), {
      cache: 'no-store', credentials: 'omit', signal: AbortSignal.any([signal, AbortSignal.timeout(7500)]),
    }));
    if (response.status === 404) return null;
    if (!response.ok) throw new Error('街景拍摄点暂不可用。');
    const { status, pano_id: pano, location: point } = await response.json();
    if (status === 'ZERO_RESULTS' || status === 'NOT_FOUND') return null;
    if (status !== 'OK' || !pano || ![point?.lng, point?.lat].every(Number.isFinite)) {
      throw new Error('街景拍摄点暂不可用。');
    }
    const distance = distanceBetween(start, coordinates(point));
    return distance >= 3 && distance <= 24 && isOnFrontage(coordinates(point), start, road) ? { pano, point } : null;
  }

  const focus = alongView(start, first.heading, 12);
  let failure;
  for (const [baseline, pitch] of [[10, -8], [18, -10]]) {
    const neighbors = await Promise.allSettled([-baseline, baseline].map(neighbor));
    signal.throwIfAborted();
    const stops = [first];
    for (const result of neighbors) {
      if (result.status === 'rejected') {
        failure = result.reason;
        continue;
      }
      const camera = result.value;
      if (camera && stops.every((stop) => stop.pano !== camera.pano
        && distanceBetween(coordinates(stop.point), coordinates(camera.point)) >= 3)) stops.push(camera);
    }
    if (stops.length < 2) continue;
    const images = await Promise.allSettled(stops.map(async ({ pano, point }, index) => {
      const heading = index === 0 ? first.heading : bearing(coordinates(point), focus);
      const pose = { pano, point, heading, pitch, fov: 64 };
      const image = await fetchStreetImage(streetViewImageUrl(pose, key), signal);
      return image ? { ...pose, image } : null;
    }));
    signal.throwIfAborted();
    failure = images.find(({ status }) => status === 'rejected')?.reason ?? failure;
    const frames = images.flatMap((image) => image.status === 'fulfilled' && image.value ? [image.value] : []);
    if (!images[0].value || frames.length < 2) continue;
    try {
      const estimated = await requestAddress('locate-street-entrance', { frames }, signal);
      if (entranceInSelection(estimated, view, road, selection)) return estimated;
    } catch (error) {
      signal.throwIfAborted();
      failure = error;
    }
  }
  if (failure) throw failure;
  return null;
}

export async function estimateStreetEntrances(views, road, selection, signal) {
  const key = getGoogleKey();
  if (!key) throw new Error('街景服务暂不可用。');
  return checkStreetTargets(views, signal, (view) => estimateForView(view, road, selection, key, signal), 3);
}

export function distinctEntranceEstimates(views, completed) {
  const estimates = views.flatMap(({ number }) => {
    const estimate = completed.get(number);
    return estimate ? [[number, estimate]] : [];
  });
  return new Map(estimates.filter(([number, estimate]) => !estimates.some(([otherNumber, other]) => otherNumber !== number
    && distanceBetween(coordinates(other.point), coordinates(estimate.point)) < 2)));
}
