const METERS_PER_DEGREE = 111_320;

export function roadSide({ signedOffset }) {
  return Math.abs(signedOffset) > 0.5 ? Math.sign(signedOffset) : 0;
}

export function distanceBetween([lng, lat], [otherLng, otherLat]) {
  const longitudeScale = Math.cos(lat * Math.PI / 180);
  return METERS_PER_DEGREE * Math.hypot((otherLng - lng) * longitudeScale, otherLat - lat);
}

export function projectOnPath([lng, lat], path, { extendEndStations = false } = {}) {
  const longitudeScale = Math.cos((path[0]?.[1] ?? lat) * Math.PI / 180) * METERS_PER_DEGREE;
  let nearest = null;
  let traveled = 0;
  let last = path.length - 1;
  if (extendEndStations) {
    while (last > 0 && path[last][0] === path[last - 1][0] && path[last][1] === path[last - 1][1]) last -= 1;
  }
  for (let i = 1; i <= last; i += 1) {
    const a = path[i - 1];
    const b = path[i];
    const x = (a[0] - lng) * longitudeScale;
    const y = (a[1] - lat) * METERS_PER_DEGREE;
    const dx = (b[0] - a[0]) * longitudeScale;
    const dy = (b[1] - a[1]) * METERS_PER_DEGREE;
    const length = Math.hypot(dx, dy);
    if (!length) continue;
    const projected = -(x * dx + y * dy) / (length * length);
    const fraction = Math.max(0, Math.min(1, projected));
    const distance = Math.hypot(x + dx * fraction, y + dy * fraction);
    if (!nearest || distance < nearest.distance) {
      // Address stations can extend past the mapped road while the projected point stays on it.
      const beyondEnd = extendEndStations && ((traveled === 0 && projected < 0) || (i === last && projected > 1));
      nearest = {
        coordinates: [a[0] + (b[0] - a[0]) * fraction, a[1] + (b[1] - a[1]) * fraction],
        distance,
        along: traveled + length * (beyondEnd ? projected : fraction),
        signedOffset: (dy * x - dx * y) / length,
        segment: i - 1,
      };
    }
    traveled += length;
  }
  return nearest;
}

export function frontageBetweenHouses(path, houses) {
  if (!path || !houses) return undefined;
  const positions = houses.flatMap(({ roadPoint }) => {
    const position = roadPoint && projectOnPath(roadPoint, path);
    return position ? [position] : [];
  }).sort((a, b) => a.along - b.along);
  const first = positions[0];
  const last = positions.at(-1);
  if (!first || last.along - first.along < 4) return undefined;
  const section = [first.coordinates, ...path.slice(first.segment + 1, last.segment + 1), last.coordinates];
  return section.filter((point, i) => i === 0 || point.some((value, axis) => value !== section[i - 1][axis]));
}

export function isOnFrontage(camera, requested, path) {
  const position = projectOnPath(camera, path);
  const target = projectOnPath(requested, path);
  return Boolean(position && target && position.distance <= 8 && Math.abs(position.along - target.along) <= 25);
}
