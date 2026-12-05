export function polygonPaths(geometry) {
  const polygons = geometry?.type === 'MultiPolygon' ? geometry.coordinates
    : geometry?.type === 'Polygon' ? [geometry.coordinates] : [];
  return polygons.map(polygon => polygon.map(ring => ring.map(([lng, lat]) => ({ lng, lat }))));
}

const COORDINATE_TOLERANCE = 1e-8;

function overlaps(a, b, segments) {
  const dx = b.lng - a.lng;
  const dy = b.lat - a.lat;
  const length = Math.hypot(dx, dy);
  if (length < COORDINATE_TOLERANCE) return [];
  const tolerance = COORDINATE_TOLERANCE / length;
  const intervals = [];
  for (const [start, end] of segments) {
    const perpendicular = ([lng, lat]) => Math.abs((lng - a.lng) * dy - (lat - a.lat) * dx) / length;
    if (perpendicular(start) > COORDINATE_TOLERANCE || perpendicular(end) > COORDINATE_TOLERANCE) continue;
    const project = ([lng, lat]) => ((lng - a.lng) * dx + (lat - a.lat) * dy) / (length * length);
    const first = project(start);
    const last = project(end);
    const lo = Math.max(0, Math.min(first, last));
    const hi = Math.min(1, Math.max(first, last));
    if (hi - lo > tolerance) intervals.push([lo < tolerance ? 0 : lo, hi > 1 - tolerance ? 1 : hi]);
  }
  return intervals.sort(([a], [b]) => a - b);
}

export function boundaryStrokes(geometry, uncertain) {
  const segments = uncertain.flatMap(line => line.slice(1).map((end, n) => [line[n], end]));
  const strokes = [];
  for (const rings of polygonPaths(geometry)) for (const ring of rings) {
    let previous;
    function append(start, end, dashed) {
      if (previous?.dashed !== dashed) {
        previous = { dashed, path: [start] };
        strokes.push(previous);
      }
      previous.path.push(end);
    }
    for (let i = 1; i < ring.length; i++) {
      const a = ring[i - 1];
      const b = ring[i];
      const point = t => ({ lng: a.lng + t * (b.lng - a.lng), lat: a.lat + t * (b.lat - a.lat) });
      const intervals = overlaps(a, b, segments);
      let position = 0;
      for (const [start, end] of intervals) {
        if (end <= position) continue;
        if (start > position) append(point(position), point(start), false);
        append(point(Math.max(start, position)), point(end), true);
        position = end;
      }
      if (position < 1) append(point(position), b, false);
    }
  }
  return strokes;
}
