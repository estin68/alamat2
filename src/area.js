import { ui } from './appLanguage.js';
const EARTH_RADIUS = 6_371_008.8;
const RADIANS = Math.PI / 180;
const EDGE_TOLERANCE = 1e-12;

function validateBounds(bounds) {
  const [west, south, east, north] = bounds;
  if (!bounds.every(Number.isFinite) || west < -180 || east > 180 || east - west > 180 || south < -90 || north > 90) {
    throw new Error(ui('请绘制一个不跨越反经线的有效范围。', 'Draw a valid area that does not cross the antimeridian.'));
  }
  const width = 2 * EARTH_RADIUS * Math.asin(Math.cos((south + north) * RADIANS / 2) * Math.sin((east - west) * RADIANS / 2));
  const height = EARTH_RADIUS * (north - south) * RADIANS;
  if (Math.min(width, height) < 1) throw new Error(ui('范围的宽和高至少需要 1 米。', 'The area must be at least 1 metre wide and 1 metre high.'));
}

export function boundsFromCorners(first, second) {
  const rawWest = Math.min(first.lng, second.lng);
  const rawEast = Math.max(first.lng, second.lng);
  const west = rawWest - 360 * Math.floor((rawWest + 180) / 360);
  const east = west + (rawEast - rawWest);
  const south = Math.min(first.lat, second.lat);
  const north = Math.max(first.lat, second.lat);

  const bounds = [west, south, east, north].map((value) => Number(value.toFixed(6)));
  validateBounds(bounds);
  return bounds;
}

export const MAX_POLYGON_POINTS = 1000;

function turn([ax, ay], [bx, by], [cx, cy]) {
  return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax);
}

function onSegment([ax, ay], [bx, by], [x, y], tolerance = 0) {
  return x >= Math.min(ax, bx) - tolerance && x <= Math.max(ax, bx) + tolerance
    && y >= Math.min(ay, by) - tolerance && y <= Math.max(ay, by) + tolerance;
}

function segmentsIntersect(a, b, c, d) {
  const abC = turn(a, b, c);
  const abD = turn(a, b, d);
  const cdA = turn(c, d, a);
  const cdB = turn(c, d, b);
  return (abC * abD < 0 && cdA * cdB < 0)
    || (abC === 0 && onSegment(a, b, c)) || (abD === 0 && onSegment(a, b, d))
    || (cdA === 0 && onSegment(c, d, a)) || (cdB === 0 && onSegment(c, d, b));
}

export function polygonArea(vertices, { preservePrecision = false } = {}) {
  if (!Array.isArray(vertices) || vertices.length < 3 || vertices.length > MAX_POLYGON_POINTS
    || vertices.some((vertex) => !Array.isArray(vertex) || vertex.length !== 2 || !vertex.every(Number.isFinite))) {
    throw new Error(ui('请用 3 到 1000 个有效的边界点圈出范围。', 'Outline the area using 3 to 1,000 valid boundary points.'));
  }
  const scale = preservePrecision ? 1 : 1_000_000;
  const points = preservePrecision ? vertices : vertices.map((vertex) => vertex.map((value) => Math.round(value * scale)));
  if (new Set(points.map(String)).size !== points.length) {
    throw new Error(ui('请用 3 到 1000 个不同的边界点圈出范围。', 'Outline the area using 3 to 1,000 distinct boundary points.'));
  }
  const lons = points.map(([lng]) => lng);
  const lats = points.map(([, lat]) => lat);
  const west = Math.min(...lons);
  const east = Math.max(...lons);
  const south = Math.min(...lats);
  const north = Math.max(...lats);
  validateBounds([west, south, east, north].map((value) => value / scale));

  const ring = [...points, points[0]];
  let doubledArea = 0;
  for (let i = 0; i < points.length; i += 1) {
    doubledArea += turn(points[0], ring[i], ring[i + 1]);
    const last = points.length - (i === 0 ? 1 : 0);
    for (let j = i + 2; j < last; j += 1) {
      if (segmentsIntersect(ring[i], ring[i + 1], ring[j], ring[j + 1])) {
        throw new Error(ui('边线相交了。撤销一个点，再沿边缘绘制。', 'The boundary lines cross. Undo a point and draw along the edge.'));
      }
    }
  }
  if (doubledArea === 0) throw new Error(ui('这些点没有围成面积，请调整边界。', 'These points enclose no area. Adjust the boundary.'));
  return { type: 'polygon', vertices: points.map(([lng, lat]) => [lng / scale, lat / scale]) };
}

export function areaFeature(area) {
  const ring = area.type === 'polygon' ? [...area.vertices, area.vertices[0]] : rectangleRing(area.bounds);
  return {
    type: 'Feature',
    properties: {},
    geometry: { type: 'Polygon', coordinates: [ring] },
  };
}

function ringContainsPoint(point, ring) {
  const [x, y] = point;
  let inside = false;
  for (let i = 1; i < ring.length; i += 1) {
    const a = ring[i - 1];
    const b = ring[i];
    const [ax, ay] = a;
    const [bx, by] = b;
    if (onSegment(a, b, point, EDGE_TOLERANCE)
      && Math.abs(turn(a, b, point)) <= EDGE_TOLERANCE * Math.hypot(bx - ax, by - ay)) return true;
    if ((ay > y) !== (by > y) && x < ax + ((bx - ax) * (y - ay)) / (by - ay)) inside = !inside;
  }
  return inside;
}

export function containsPoint(point, { geometry }) {
  const polygons = geometry.type === 'MultiPolygon' ? geometry.coordinates : [geometry.coordinates];
  return polygons.some(([outer, ...holes]) => ringContainsPoint(point, outer)
    && !holes.some((hole) => ringContainsPoint(point, hole)));
}

export function segmentIntersectsArea(start, end, area) {
  if (containsPoint(start, area) || containsPoint(end, area)) return true;
  const { geometry } = area;
  const polygons = geometry.type === 'MultiPolygon' ? geometry.coordinates : [geometry.coordinates];
  return polygons.some((polygon) => polygon.some((ring) =>
    ring.some((point, index) => index > 0 && segmentsIntersect(start, end, ring[index - 1], point))));
}

export function firstSegmentContact(start, end, area) {
  if (containsPoint(start, area)) return 0;
  const dx = end[0] - start[0];
  const dy = end[1] - start[1];
  const squaredLength = dx * dx + dy * dy;
  if (!squaredLength) return Infinity;
  const { geometry } = area;
  const polygons = geometry.type === 'MultiPolygon' ? geometry.coordinates : [geometry.coordinates];
  let first = Infinity;
  for (const rings of polygons) {
    for (const ring of rings) {
      for (let index = 1; index < ring.length; index += 1) {
        const a = ring[index - 1];
        const b = ring[index];
        if (!segmentsIntersect(start, end, a, b)) continue;
        const x = a[0] - start[0];
        const y = a[1] - start[1];
        const edgeX = b[0] - a[0];
        const edgeY = b[1] - a[1];
        const cross = dx * edgeY - dy * edgeX;
        const fraction = cross ? (x * edgeY - y * edgeX) / cross
          : ((x * dx + y * dy) + Math.min(0, edgeX * dx + edgeY * dy)) / squaredLength;
        first = Math.min(first, Math.max(0, fraction));
      }
    }
  }
  return first;
}

export function convexAreaCovers(outer, inner) {
  const outline = areaFeature(outer);
  if (outer.type === 'polygon') {
    const vertices = outline.geometry.coordinates[0].slice(0, -1);
    const bends = vertices.map((vertex, index) =>
      turn(vertices.at(index - 1), vertex, vertices[(index + 1) % vertices.length]));
    if (bends.some((bend) => bend > 0) && bends.some((bend) => bend < 0)) return false;
  }
  return areaFeature(inner).geometry.coordinates[0].every((point) => containsPoint(point, outline));
}

export function areaBounds(area) {
  if (area.type === 'rectangle') return area.bounds;

  const lngs = area.vertices.map(([lng]) => lng);
  const lats = area.vertices.map(([, lat]) => lat);
  return [Math.min(...lngs), Math.min(...lats), Math.max(...lngs), Math.max(...lats)];
}

function rectangleRing([west, south, east, north]) {
  return [[west, south], [east, south], [east, north], [west, north], [west, south]];
}

export function areaFromCapture(coordinates) {
  if (!Array.isArray(coordinates)) throw new Error(ui('这条采集记录没有有效的选区。', 'This survey record has no valid selection.'));
  const first = coordinates[0];
  const last = coordinates.at(-1);
  const closed = coordinates.length > 1 && first?.[0] === last?.[0] && first?.[1] === last?.[1];
  const polygon = polygonArea(closed ? coordinates.slice(0, -1) : coordinates);
  if (polygon.vertices.length !== 4) return polygon;

  const bounds = areaBounds(polygon);
  const corners = new Set(rectangleRing(bounds).map(String));
  return polygon.vertices.every((vertex) => corners.has(String(vertex)))
    ? { type: 'rectangle', bounds } : polygon;
}

