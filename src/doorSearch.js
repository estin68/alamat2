import { areaFeature, containsPoint, firstSegmentContact, segmentIntersectsArea } from './area.js';
import { distanceBetween, projectOnPath, roadSide } from './lineGeometry.js';

const STREET_TOLERANCE = 28;
const ROAD_EDGE = 3;

function closestPath(point, paths) {
  return paths.map((path, index) => ({ ...projectOnPath(point, path), index }))
    .filter(({ coordinates }) => coordinates)
    .sort((a, b) => a.distance - b.distance)[0];
}

function slicePath(path, from, to) {
  let along = 0;
  const points = [];
  for (let i = 1; i < path.length; i += 1) {
    const start = path[i - 1];
    const end = path[i];
    const length = distanceBetween(start, end);
    if (!length) continue;
    for (const station of [Math.max(from, along), Math.min(to, along + length)]) {
      if (station < along || station > along + length || station < from || station > to) continue;
      const fraction = (station - along) / length;
      const point = start.map((coord, axis) => coord + fraction * (end[axis] - coord));
      if (!points.length || distanceBetween(points.at(-1), point) > .01) points.push(point);
    }
    along += length;
  }
  return points;
}

function rangeFor(path, junctions, along) {
  const length = path.slice(1).reduce((total, point, i) => total + distanceBetween(path[i], point), 0);
  const cuts = junctions.map((point) => projectOnPath(point, path)).filter((pos) => pos.distance < 1)
    .map((pos) => pos.along).sort((a, b) => a - b);
  // At an intersection there can be a house on either corner of the same street.
  const lower = cuts.findLast((cut) => cut < along - 2) ?? 0;
  const upper = cuts.find((cut) => cut > along + 2) ?? length;
  return [lower, upper];
}

function footprints(buildings, path, lower, upper) {
  const frontage = buildings.flatMap((ring) => {
    const vertices = ring.slice(0, -1);
    if (vertices.length < 3) return [];
    const point = [0, 1].map((axis) => vertices.reduce((sum, vertex) => sum + vertex[axis], 0) / vertices.length);
    const position = projectOnPath(point, path);
    const projections = vertices.map((vertex) => projectOnPath(vertex, path));
    const stations = projections.map((item) => item.along);
    const start = Math.min(...stations);
    const end = Math.max(...stations);
    const depth = projections.map(({ signedOffset }) => Math.abs(signedOffset));
    const front = Math.min(...depth);
    const side = roadSide(position);
    if (!side || position.distance < ROAD_EDGE || position.distance > STREET_TOLERANCE
      || position.along < lower || position.along > upper || end - start < 3 || Math.max(...depth) - front < 3) return [];
    return [{ point, ring, side, along: position.along, front, start, end, single: end - start <= 16 }];
  });
  // Garden structures and rear buildings should not count as a second frontage.
  return frontage.filter((door) => !frontage.some((other) => door.side === other.side && other.front + 3 < door.front
    && Math.min(door.end, other.end) - Math.max(door.start, other.start) >= (door.end - door.start) * .65));
}

function neighboringAnchors(number, references, path, lower, upper, junctions) {
  if (!/^\d+$/.test(number)) return null;
  const byNumber = new Map();
  for (const ref of references) {
    if (!/^\d+$/.test(ref.number) || (Number(ref.number) - Number(number)) % 2) continue;
    const position = projectOnPath(ref.point, path);
    if (position.distance < ROAD_EDGE || position.distance > STREET_TOLERANCE
      || position.along < lower || position.along > upper) continue;
    const existing = byNumber.get(Number(ref.number));
    const item = { ...ref, ...position, side: roadSide(position), value: Number(ref.number) };
    if (!existing) byNumber.set(item.value, item);
    else if (existing.side !== item.side || Math.abs(existing.along - item.along) > 7) return null;
  }
  const anchors = [...byNumber.values()].sort((a, b) => a.value - b.value);
  const before = anchors.findLast((ref) => ref.value < Number(number));
  const after = anchors.find((ref) => ref.value > Number(number));
  if (!before || !after || before.side !== after.side || anchors.some((ref) => ref.side !== before.side)) return null;
  const direction = Math.sign(after.along - before.along);
  const unit = Math.abs(after.along - before.along) / ((after.value - before.value) / 2);
  if (junctions.some((point) => {
    const { along, distance } = projectOnPath(point, path);
    return distance < 1 && direction * (along - before.along) > 1 && direction * (after.along - along) > 1;
  })) return null;
  if (unit < 3 || unit > 18 || anchors.some((ref, i) => i && direction * (ref.along - anchors[i - 1].along) <= 1)) return null;
  return { before, after, side: before.side, unit, fraction: (Number(number) - before.value) / (after.value - before.value) };
}

function oneDoorPerNumber(doors, before, after, unit) {
  const interior = doors.filter((door) => door.along > Math.min(before.along, after.along) + unit * .35
    && door.along < Math.max(before.along, after.along) - unit * .35).sort((a, b) => a.along - b.along);
  if (after.along < before.along) interior.reverse();
  if (interior.length !== (after.value - before.value) / 2 - 1) return [];
  const along = [before.along, ...interior.map((door) => door.along), after.along];
  return interior.every(({ single }) => single) && along.every((station, i) =>
    i === 0 || (Math.abs(station - along[i - 1]) >= unit * .5 && Math.abs(station - along[i - 1]) <= unit * 1.5))
    ? interior : [];
}

function usable(points, paths) {
  return points.flatMap((item) => {
    const location = closestPath(item.point, paths);
    return location && location.distance <= STREET_TOLERANCE ? [{ ...item, location }] : [];
  });
}

function frontageView({ ring }, path) {
  const edges = ring.slice(1).map((end, index) => {
    const start = ring[index];
    const coordinates = start.map((value, axis) => (value + end[axis]) / 2);
    return { coordinates, length: distanceBetween(start, end), road: projectOnPath(coordinates, path) };
  });
  const nearest = Math.min(...edges.map(({ road }) => road.distance));
  const front = edges.filter(({ road }) => road.distance <= nearest + 2)
    .sort((a, b) => b.length - a.length)[0];
  return { coordinates: front.coordinates, roadPoint: front.road.coordinates, frontagePath: path };
}

export function alongView([lng, lat], heading, meters) {
  const angle = heading * Math.PI / 180;
  return [
    lng + meters * Math.sin(angle) / (111_320 * Math.cos(lat * Math.PI / 180)),
    lat + meters * Math.cos(angle) / 111_320,
  ];
}

export function reviewedDoorTarget(candidate, viewpoint) {
  const { lng, lat } = viewpoint?.point ?? {};
  if (![lng, lat, viewpoint?.heading].every(Number.isFinite)) return null;
  const camera = [lng, lat];
  const nearby = closestPath(camera, candidate.paths ?? []);
  if (!nearby || nearby.distance > 12) return null;
  const outlines = (candidate.buildings ?? []).filter((ring) => ring.length >= 4)
    .map((ring) => ({ geometry: { type: 'Polygon', coordinates: [ring] } }));

  function firstBuilding(heading) {
    const length = 35;
    const end = alongView(camera, heading, length);
    const [first, next] = outlines.map((outline) => ({ outline, fraction: firstSegmentContact(camera, end, outline) }))
      .filter(({ fraction }) => Number.isFinite(fraction)).sort((a, b) => a.fraction - b.fraction);
    if (!first || first.fraction * length < 2 || (next && (next.fraction - first.fraction) * length < 1)) return null;
    return { outline: first.outline, point: {
      lng: lng + (end[0] - lng) * first.fraction, lat: lat + (end[1] - lat) * first.fraction,
    } };
  }

  const target = firstBuilding(viewpoint.heading);
  // A shared roof can be a candidate, but this view cannot place an individual gate.
  if (!target || [-5, 5].some((offset) => firstBuilding(viewpoint.heading + offset)?.outline !== target.outline)) return null;
  return { point: target.point, footprint: target.outline.geometry };
}

export function savedDoorViewProof(candidate, houseNumber, evidence, selection) {
  const viewpoint = (evidence.streetReview ?? evidence.facade ?? evidence.streetRead)?.viewpoint;
  const { point, heading } = viewpoint ?? {};
  if (!viewpoint?.pano || ![point?.lng, point?.lat, heading].every(Number.isFinite)) return null;
  const reviewedTarget = reviewedDoorTarget(candidate, viewpoint);
  if (selection) {
    const camera = [point.lng, point.lat];
    const inSelection = reviewedTarget
      ? containsPoint([reviewedTarget.point.lng, reviewedTarget.point.lat], selection)
      : segmentIntersectsArea(alongView(camera, heading, 4), alongView(camera, heading, 24), selection);
    if (!inSelection) return null;
  }
  return { point, houseNumber, ...evidence, viewpoint, estimated: true, reviewedTarget };
}

export function streetPreviewArea(area, addressView) {
  const point = addressView?.reviewedTarget?.point ?? addressView?.point;
  if (!area || !point) return null;
  const outline = areaFeature(area);
  const coordinates = [point.lng, point.lat];
  return containsPoint(coordinates, outline) || projectOnPath(coordinates, outline.geometry.coordinates[0])?.distance <= 12
    ? area : null;
}

export function streetPreviewSearch(addressTarget, geometry) {
  if (!addressTarget) {
    const radius = Math.min(250, Math.max(60, Math.ceil(geometry.diagonal / 2)));
    return { location: geometry.center, radius };
  }
  const { point, frontagePath } = addressTarget;
  if (!frontagePath) return { location: point, radius: 25 };
  const projection = projectOnPath([point.lng, point.lat], frontagePath);
  if (!projection || projection.distance > 35) return null;
  const [lng, lat] = projection.coordinates;
  return { location: { lng, lat }, radius: 25, roadPoint: projection.coordinates, frontagePath };
}

export function doorEstimate(candidate, number, matches = [], references = [], { camera, ambiguous = false } = {}) {
  const { paths, junctions = [], buildings = [] } = candidate;
  const matchesOnStreet = usable(matches.filter((item) => item.number === number), paths);
  const direct = matchesOnStreet[0];
  const disagreement = direct && matchesOnStreet.some(({ point, location }) => location.index !== direct.location.index
    || distanceBetween(point, direct.point) > 6);
  const known = usable([...(candidate.entranceReferences ?? []), ...references], paths);
  const supportedRuns = known.filter(({ number: ref }) => Number(ref) < Number(number)).flatMap(({ location }) => {
    const path = paths[location.index];
    const anchors = neighboringAnchors(number, known.filter((item) => item.location.index === location.index), path,
      ...rangeFor(path, junctions, location.along), junctions);
    return anchors ? [{ index: location.index, ...anchors }] : [];
  });
  const distinctRuns = supportedRuns.filter((run, index) => supportedRuns.findIndex((item) => item.index === run.index
    && item.before.along === run.before.along && item.after.along === run.after.along) === index);
  const run = distinctRuns.length === 1 ? distinctRuns[0] : null;
  const cameraPosition = camera && closestPath([camera.lng, camera.lat], paths);
  const nearbyCamera = cameraPosition?.distance <= 12 ? cameraPosition : null;
  const fallback = closestPath(candidate.point, paths);
  const hint = direct && !disagreement ? direct.location : run ? { ...run.before, index: run.index,
    along: run.before.along + run.fraction * (run.after.along - run.before.along) } : nearbyCamera ?? fallback;
  if (!hint) return null;
  const path = paths[hint.index];
  const [lower, upper] = rangeFor(path, junctions, hint.along);
  // A photograph's camera and older street references can limit the search area, but only
  // located entrances and off-centre address points can establish a side and a numbering run.
  const anchors = !direct && distinctRuns.length > 1 ? null
    : neighboringAnchors(number, known.filter(({ location }) => location.index === hint.index),
      path, lower, upper, junctions);
  const { before, after } = anchors ?? {};
  const along = anchors ? before.along + anchors.fraction * (after.along - before.along) : hint.along;
  const frontage = footprints(buildings, path, lower, upper);
  const occupied = new Set();
  for (const ref of known) {
    if (ref.number === number || ref.source === 'provider' || ref.location.index !== hint.index) continue;
    const doors = frontage.filter(({ side, start, end, front, single }) => single && side === roadSide(ref.location)
      && start <= ref.location.along && ref.location.along <= end && ref.location.distance >= front - 8);
    if (doors.length === 1) occupied.add(doors[0]);
  }
  const allDoors = frontage.filter((door) => !occupied.has(door));
  const hits = direct && !disagreement
    ? allDoors.filter((door) => door.single && containsPoint(direct.point, {
      geometry: { type: 'Polygon', coordinates: [door.ring] },
    })) : [];
  const near = anchors?.side ? allDoors.filter((door) => door.side === anchors.side) : allDoors;
  const ordinal = anchors && oneDoorPerNumber(near, before, after, anchors.unit)[(Number(number) - before.value) / 2 - 1];
  const conflictingRoofs = ordinal && hits.length === 1 && hits[0] !== ordinal;
  const conflictingClues = conflictingRoofs || (anchors && direct && (Math.abs(direct.location.along - along) > anchors.unit
    || (direct.location.distance >= ROAD_EDGE && roadSide(direct.location) !== anchors.side)));
  const useRun = anchors && !conflictingClues && !disagreement;
  const preferred = !ambiguous && !disagreement && !conflictingClues
    ? (hits.length === 1 ? hits[0] : ordinal || null) : null;
  const observed = candidate.observed === number ? projectOnPath(candidate.point, path) : null;
  const observedDoors = observed?.distance >= ROAD_EDGE ? allDoors.filter((door) =>
    door.side === roadSide(observed) && observed.along >= door.start - 6 && observed.along <= door.end + 6
    && distanceBetween(candidate.point, frontageView(door, path).coordinates) <= 6) : [];
  const observedDoor = observedDoors.length === 1 ? observedDoors[0] : null;
  const suggestedDoor = ambiguous || disagreement || conflictingClues || (preferred && observedDoor && preferred !== observedDoor)
    ? null : preferred || observedDoor;
  const hasRange = useRun || Boolean(direct && !disagreement && !conflictingClues);
  const radius = useRun ? Math.max(6, anchors.unit) : 16;
  const fullRange = !hasRange && !nearbyCamera && !candidate.reference && !candidate.observed && !conflictingRoofs;
  const extent = hasRange ? radius : nearbyCamera ? 26 : 45;
  const shortest = [Math.max(lower, along - extent), Math.min(upper, along + extent)];
  const section = slicePath(path, ...shortest);
  const candidates = hasRange && !conflictingClues
    ? (useRun || (direct && direct.location.distance >= ROAD_EDGE) ? near.filter((door) =>
      useRun || door.side === roadSide(direct.location)) : near)
      .filter((door) => door.start < along + radius && door.end > along - radius)
      .sort((a, b) => Math.abs(a.along - along) - Math.abs(b.along - along)).slice(0, 4)
    : conflictingRoofs ? [ordinal, hits[0]] : [];
  if (preferred && !candidates.includes(preferred)) candidates.unshift(preferred);
  if (suggestedDoor && !candidates.includes(suggestedDoor)) {
    candidates.unshift(suggestedDoor);
    if (candidates.length > 4) candidates.pop();
  }
  const mapPoint = slicePath(path, Math.max(0, along - .1), along + .1).at(0) ?? hint.coordinates;
  const features = [
    ...(fullRange ? paths : [section]).filter((line) => line.length > 1).map((line) =>
      ({ type: 'Feature', properties: { kind: 'street' }, geometry: { type: 'LineString', coordinates: line } })),
    ...candidates.map((door) => ({ type: 'Feature', properties: { kind: 'building', preferred: door === preferred },
      geometry: { type: 'Polygon', coordinates: [door.ring] } })),
  ];
  const bounds = features.flatMap(({ geometry }) => geometry.type === 'Polygon' ? geometry.coordinates[0] : geometry.coordinates)
    .reduce(([w, s, e, n], [x, y]) => [Math.min(w, x), Math.min(s, y), Math.max(e, x), Math.max(n, y)], [...mapPoint, ...mapPoint]);
  const [lng, lat] = mapPoint;
  const streetTargets = candidates.map((door, index) => ({
    id: `candidate-${index + 1}`, badge: String(index + 1), label: `候选建筑 ${index + 1}`,
    state: 'review', statusLabel: '门口待核对', ...frontageView(door, path),
    footprint: { type: 'Feature', geometry: { type: 'Polygon', coordinates: [door.ring] },
      properties: { houseId: `candidate-${index + 1}`, estimated: true } },
  }));
  return {
    point: { lng, lat }, bounds, collection: { type: 'FeatureCollection', features },
    preferred: preferred ? { lng: preferred.point[0], lat: preferred.point[1] } : null,
    buildings: candidates.length,
    streetTargets,
    suggestedFrontage: streetTargets[candidates.indexOf(suggestedDoor)],
    range: useRun ? [before.number, after.number] : null,
    independentRange: Boolean(useRun && ordinal && preferred === ordinal
      && ['verified', 'facade', 'street_read'].includes(before.source) && ['verified', 'facade', 'street_read'].includes(after.source)),
    hasScanAnchor: Boolean(hasRange || nearbyCamera || candidate.reference || candidate.observed),
    provider: Boolean(direct && !disagreement), conflict: Boolean(disagreement || conflictingClues),
  };
}
