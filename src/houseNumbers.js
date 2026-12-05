import { projectOnPath, roadSide } from './lineGeometry.js';

const projectAddress = (point, path) => projectOnPath(point, path, { extendEndStations: true });

function projectRow(ordered, frontagePath) {
  if (!frontagePath) return null;
  const projected = ordered.map(({ coordinates }) => projectAddress(coordinates, frontagePath));
  if (projected.some((position) => !position)) return null;
  const side = projected[0] && roadSide(projected[0]);
  if (!side || projected.some((position) => roadSide(position) !== side)) return null;
  return { side, stations: projected.map(({ along }) => along) };
}

export function matchRowNumbers(ordered, frontagePath, addresses, directMatches) {
  const numbers = Object.create(null);
  if (!frontagePath || ordered.length < 2 || addresses.size < ordered.length) return numbers;

  const row = projectRow(ordered, frontagePath);
  if (!row) return numbers;
  const { side, stations } = row;
  const spacing = (stations.at(-1) - stations[0]) / (stations.length - 1);
  if (spacing <= 0 || stations.some((station, index) => index > 0 && (
    station - stations[index - 1] < spacing * 0.5 || station - stations[index - 1] > spacing * 1.5
  ))) return numbers;

  const known = ordered.map(({ id, number }) => number ?? directMatches?.get(id)?.number);
  const allowDisplacement = ordered.length >= 4 && known.some(Boolean);
  const midpoints = stations.slice(1).map((station, index) => (station + stations[index]) / 2);
  const edgeMargin = spacing * 0.75;
  const start = allowDisplacement ? stations[0] - edgeMargin : 2 * stations[0] - midpoints[0];
  const end = allowDisplacement ? stations.at(-1) + edgeMargin : 2 * stations.at(-1) - midpoints.at(-1);
  const limits = [start, ...midpoints, end];
  const matches = [...addresses.values()].flatMap(({ number, point, roofHouseId }) => {
    const position = projectAddress(point, frontagePath);
    return position && roadSide(position) === side && position.along >= start
      && position.along <= end ? [{ number, station: position.along, roofHouseId }] : [];
  }).sort((a, b) => a.station - b.station);
  if (matches.length !== ordered.length) return numbers;

  const first = Number(matches[0].number);
  const step = Number(matches[1].number) - first;
  // A pin that crosses into a neighbor's slot can shift the whole row by one.
  // Permit displaced pins only if other evidence fixes the alignment.
  if (Math.abs(step) !== 2 || matches.some(({ number, station, roofHouseId }, index) =>
    !/^\d+$/.test(number) || Number(number) !== first + index * step
    || (index > 0 && station <= matches[index - 1].station)
    || (!allowDisplacement && (station <= limits[index] || station >= limits[index + 1]))
    || Math.abs(station - stations[index]) > spacing + edgeMargin
    || (roofHouseId && roofHouseId !== ordered[index].id)
    || (known[index] && known[index] !== number)
  )) return numbers;

  ordered.forEach(({ id }, index) => { numbers[id] = matches[index].number; });
  return numbers;
}

export function orderHouses(houses, rowAxis, frontagePath) {
  if (houses.length < 2) return houses;

  let position;
  const direction = rowAxis ?? (frontagePath?.length >= 2 ? [frontagePath[0], frontagePath.at(-1)] : null);
  if (direction && direction[0].some((value, axis) => value !== direction[1][axis])) {
    const [[lng, lat], [endLng, endLat]] = direction;
    const scale = Math.cos(lat * Math.PI / 180);
    const dx = (endLng - lng) * scale;
    const dy = endLat - lat;
    position = (house) => (house.coordinates[0] - lng) * scale * dx + (house.coordinates[1] - lat) * dy;
  } else {
    const xs = houses.map(({ coordinates }) => coordinates[0]);
    const ys = houses.map(({ coordinates }) => coordinates[1]);
    const meanLat = ys.reduce((sum, lat) => sum + lat, 0) / houses.length;
    const axis = (Math.max(...xs) - Math.min(...xs)) * Math.cos(meanLat * Math.PI / 180)
      >= Math.max(...ys) - Math.min(...ys) ? 0 : 1;
    position = (house) => house.coordinates[axis];
  }
  const stations = !rowAxis && frontagePath
    ? new Map(houses.map(({ id, coordinates }) => [id, projectAddress(coordinates, frontagePath)?.along ?? 0]))
    : null;
  const compare = (a, b) => (stations ? stations.get(a.id) - stations.get(b.id) : 0) || position(a) - position(b);
  return [...houses].sort(compare);
}
