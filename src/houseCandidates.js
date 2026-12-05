import { containsPoint, firstSegmentContact, segmentIntersectsArea } from './area.js';
import { distanceBetween, projectOnPath, roadSide } from './lineGeometry.js';

export const SAME_DOOR_METERS = 1;
const POSITION_ROUNDOFF_METERS = 0.01;
const MAX_GATE_OFFSET_METERS = 10;
const MAX_UNMAPPED_GATE_CORRECTION_METERS = 2;
const ENTRANCE_MARGIN_METERS = 1;
export const housePosition = (house) => house.streetEntrance?.coordinates ?? house.coordinates;
export const candidateOutlineId = (house) => house.outlineId ?? house.id;

export function matchesReviewedPositions(houses, reviewed) {
  return Boolean(reviewed && reviewed.size === houses.length && houses.every(({ id, coordinates }) => {
    const position = reviewed.get(id);
    return position && distanceBetween(position, coordinates) <= POSITION_ROUNDOFF_METERS;
  }));
}

export function canKeepRowFit(previous, next, selection, nested = false) {
  const nextStatus = next.frontage?.status;
  if (previous.frontage?.status !== 'matched' || !['matched', 'ambiguous', 'none', 'unavailable'].includes(nextStatus)) return false;

  const retained = previous.candidates.filter(({ coordinates }) => containsPoint(coordinates, selection));
  if (!retained.length) return false;
  const changedRoad = nextStatus === 'ambiguous' || (nextStatus === 'matched' && (
    previous.frontage.name !== next.frontage.name || !retained.every(({ roadPoint }) => roadPoint
      && projectOnPath(roadPoint, next.frontage.path)?.distance <= 2)
  ));
  if (changedRoad && !nested) {
    const measured = retained.map(primaryRoofForOutline).filter(Boolean);
    const corroborated = new Set(next.footprints.flatMap(({ id, estimated, sourceIds }) => estimated ? sourceIds ?? [] : [id]));
    if (!measured.length || !measured.every((id) => corroborated.has(id))) return false;
  }
  if (nextStatus === 'matched' && !changedRoad && next.candidates.length >= retained.length) return false;

  const represented = new Set(retained.flatMap(({ id, sourceIds }) => [id, ...(sourceIds ?? [])]));
  if (next.candidates.some(({ id, sourceIds }) => !represented.has(id)
    || sourceIds?.some((source) => !represented.has(source)))) return false;
  for (const { id } of previous.footprints) represented.add(id);

  // A crop can move the estimated frontage to the rear of the same houses.
  return !next.footprints.some(({ id, verificationOnly }) => (changedRoad || !verificationOnly) && !represented.has(id));
}

function missesFrontage(point, path) {
  const projected = projectOnPath(point, path);
  return !projected || projected.distance > 2;
}

export function conflictsWithEstablishedFrontage(previous, next, selection, houses = []) {
  if (previous.frontage?.status !== 'matched' || next.frontage?.status !== 'matched') return false;
  const observed = observedRoofIds(next.footprints, next.candidates);
  const previousEntrances = new Map(previous.candidates.flatMap((candidate) => {
    const roofId = primaryRoofForOutline(candidate);
    return roofId && candidate.roadPoint ? [[roofId, candidate]] : [];
  }));
  for (const house of houses) {
    const roofId = mappedOutlineFor(house);
    if (!roofId) continue;
    const coordinates = housePosition(house);
    const savedRoad = house.gateFrontagePath && projectOnPath(coordinates, house.gateFrontagePath)?.coordinates;
    const roadPoint = savedRoad ?? house.roofRoadPoint ?? previousEntrances.get(roofId)?.roadPoint;
    if (roadPoint) previousEntrances.set(roofId, { coordinates, roadPoint });
  }
  return [...previousEntrances].some(([roofId, { coordinates, roadPoint }]) => observed.has(roofId)
    && containsPoint(coordinates, selection) && missesFrontage(roadPoint, next.frontage.path));
}

export function primaryRoofForOutline({ id, estimated, sourceIds }) {
  return !estimated || sourceIds?.includes(id) ? id : undefined;
}

export function mappedOutlineFor(house) {
  if (house.mappedOutlineId) return house.mappedOutlineId;
  const outlineId = candidateOutlineId(house);
  if (house.sourceIds?.includes(outlineId)) return outlineId;
  if (house.estimated || house.manual) return undefined;
  return outlineId;
}

function roofSourcesFor(house) {
  return [mappedOutlineFor(house), ...(house.sourceIds ?? [])].filter(Boolean);
}

export function isUnmappedManualGate(house) {
  return house.manual && !house.estimate && !roofSourcesFor(house).length;
}

function mappedRoofAnchor(candidate, outline) {
  return candidate?.roofAnchor ?? candidate?.sourceRoof?.anchor ?? (outline && !outline.estimated ? outline.anchor : undefined);
}

function hasMeasuredApproach(house) {
  return Boolean(mappedOutlineFor(house) && house.roofAnchor && house.roofRoadPoint);
}

export function removalForHouse(house, candidate, outline) {
  const mappedId = mappedOutlineFor(house) ?? (candidate && primaryRoofForOutline(candidate));
  if (house.added && !mappedId && !candidate && !house.estimate && !house.sourceIds?.length) return null;
  const gateLocated = hasLocatedGate(house);
  const retainApproach = gateLocated || hasMeasuredApproach(house);
  const estimate = house.estimate ?? (outline?.estimated ? outline : null);
  return {
    primaryRoofId: mappedId,
    sourceIds: [mappedId, ...(house.sourceIds ?? [])].filter(Boolean),
    positions: candidate ? [housePosition(house), candidate.coordinates] : [housePosition(house)],
    estimate,
    canMatchSetback: !house.added && Boolean(estimate && hasAddressEdits(house)),
    roofAnchor: retainApproach ? house.roofAnchor : undefined,
    roofRoadPoint: retainApproach ? house.roofRoadPoint : undefined,
  };
}

export function hasNumberEvidence({ number, entry, photoNumber, photoName }) {
  return Boolean(number || entry || photoName || photoNumber !== undefined);
}

export function hasLocatedGate(house) {
  return Boolean(house.streetEntrance || house.gateLocated);
}

export function hasAddressEdits(house) {
  return house.manual || hasLocatedGate(house) || hasNumberEvidence(house);
}

function containingOutline(footprints, house) {
  const point = housePosition(house);
  const original = candidateOutlineId(house);
  const knownRoof = mappedOutlineFor(house);
  let nearest;
  let bestDistance = Infinity;
  for (const outline of footprints) {
    if (!containsPoint(point, outline)) continue;
    // A stable source match takes precedence if a door lies on two boundaries.
    const sameMappedRoof = !outline.estimated && outline.id === knownRoof;
    const sameSource = outline.id === original || house.sourceIds?.includes(outline.id) || outline.sourceIds?.includes(original);
    const distance = sameMappedRoof ? -2 : sameSource ? -1 : distanceBetween(outline.anchor, point);
    if (distance < bestDistance) {
      nearest = outline;
      bestDistance = distance;
    }
  }
  return nearest;
}

function uniqueEntranceOutline(matches) {
  matches.sort((a, b) => a.offset - b.offset);
  const [nearest, next] = matches;
  if (nearest && next && next.offset - nearest.offset < ENTRANCE_MARGIN_METERS) return null;
  return nearest?.outline;
}

function roofApproachEnd(gate, position) {
  if (!position || !roadSide(position)) return null;
  const scale = MAX_GATE_OFFSET_METERS / position.distance;
  return gate.map((value, axis) => value + (value - position.coordinates[axis]) * scale);
}

function followsRoofApproach(gate, position, outline) {
  const beyond = roofApproachEnd(gate, position);
  return beyond && segmentIntersectsArea(gate, beyond, outline);
}

function entranceMatch(outline, frontagePath) {
  return outline ? { outline, frontagePath } : outline;
}

function measuredOutlines(houses, footprints, candidates) {
  const measured = new Map();
  for (const house of houses) {
    const roof = house.mappedRoof ?? house.sourceRoof;
    if (roof) measured.set(roof.id, roof);
  }
  for (const { sourceRoof } of candidates) {
    if (sourceRoof) measured.set(sourceRoof.id, sourceRoof);
  }
  for (const outline of footprints) {
    if (!outline.estimated) measured.set(outline.id, outline);
  }
  return measured;
}

function observedRoofIds(footprints, candidates) {
  const ids = new Set(measuredOutlines([], footprints, candidates).keys());
  for (const { sourceIds } of [...candidates, ...footprints]) {
    for (const id of sourceIds ?? []) ids.add(id);
  }
  return ids;
}

export function findEntranceMatch(footprints, candidates, house, frontagePath, gate = housePosition(house), retained = []) {
  const outlines = new Map(footprints.map((outline) => [outline.id, outline]));
  const savedRoof = mappedOutlineFor(house);
  const measured = measuredOutlines([house, ...retained], footprints, candidates);
  if (hasLocatedGate(house)) {
    const knownSources = new Set(roofSourcesFor(house));
    const competingSources = new Set(retained.filter(hasAddressEdits).flatMap(roofSourcesFor));
    const knownOutlines = [...knownSources].map((id) => measured.get(id)).filter(Boolean);
    const competingRoofs = [...measured.values()].filter(({ id }) => !knownSources.has(id) || competingSources.has(id));
    if (!savedRoof && house.estimate) knownOutlines.push(house.estimate);
    const containing = knownOutlines.find((outline) => containsPoint(gate, outline));
    if (containing) return entranceMatch(containing, house.gateFrontagePath ?? frontagePath);
    // A resized selection can temporarily match a rear road instead of the verified frontage.
    for (const path of [house.gateFrontagePath, frontagePath]) {
      if (!path) continue;
      const beyond = roofApproachEnd(gate, projectOnPath(gate, path));
      if (!beyond) continue;
      let closest;
      let distance = Infinity;
      for (const outline of knownOutlines) {
        const contact = firstSegmentContact(gate, beyond, outline);
        if (contact < distance) {
          closest = outline;
          distance = contact;
        }
      }
      if (!closest) continue;
      if (competingRoofs.some((outline) => firstSegmentContact(gate, beyond, outline) <= distance)) return null;
      return entranceMatch(closest, path);
    }
    const path = house.gateFrontagePath ?? frontagePath;
    const previousGate = housePosition(house);
    const before = path && projectOnPath(previousGate, path);
    const after = path && projectOnPath(gate, path);
    if (isUnmappedManualGate(house) && distanceBetween(gate, previousGate) <= MAX_UNMAPPED_GATE_CORRECTION_METERS) {
      if ((!before || !after || roadSide(before) * roadSide(after) >= 0)
        && !competingRoofs.some((outline) => followsRoofApproach(gate, after, outline)
          && (competingSources.has(outline.id) || !followsRoofApproach(previousGate, before, outline)))) return undefined;
    }
    if (savedRoof && before && after && roadSide(before) * roadSide(after) > 0
      && !knownOutlines.some((outline) => followsRoofApproach(previousGate, before, outline))) {
      const fallback = matchUnverifiedEntrance(outlines, candidates, measured, house, path, gate);
      const primary = fallback?.outline && primaryRoofForOutline(fallback.outline);
      if (knownSources.has(primary) && !competingSources.has(primary)) return fallback;
    }
    return null;
  }
  return matchUnverifiedEntrance(outlines, candidates, measured, house, frontagePath, gate);
}

function matchUnverifiedEntrance(outlines, candidates, measured, house, frontagePath, gate) {
  const savedRoof = mappedOutlineFor(house);
  const original = measured.get(savedRoof);
  if (original && containsPoint(gate, original)) return entranceMatch(original, frontagePath);
  const gateFrontage = frontagePath && projectOnPath(gate, frontagePath);
  const roofOutlines = [...measured.values()];
  const containingRoofs = roofOutlines.filter((roof) => containsPoint(gate, roof));
  const measuredHits = containingRoofs.length ? containingRoofs
    : roofOutlines.filter((roof) => followsRoofApproach(gate, gateFrontage, roof));
  if (measuredHits.length) {
    const [roof] = measuredHits;
    return measuredHits.length === 1 ? entranceMatch(outlines.get(roof.id) ?? roof, frontagePath) : null;
  }
  const containing = candidates.map(({ id }) => outlines.get(id)).filter((outline) => outline && containsPoint(gate, outline));
  if (containing.length) {
    const existing = containing.find(({ id }) => id === savedRoof)
      ?? containing.find(({ id }) => id === candidateOutlineId(house));
    if (existing) return entranceMatch(existing, frontagePath);
    const sources = new Set(roofSourcesFor(house));
    const related = containing.filter((outline) => sharesRoof(outline, sources));
    return entranceMatch(uniqueEntranceOutline((related.length ? related : containing)
      .map((outline) => ({ outline, offset: distanceBetween(outline.anchor, gate) }))), frontagePath);
  }

  const side = gateFrontage && roadSide(gateFrontage);
  let opposite = false;
  const nearby = candidates.flatMap((candidate) => {
    const outline = outlines.get(candidate.id);
    const distance = distanceBetween(candidate.coordinates, gate);
    if (!outline || distance > MAX_GATE_OFFSET_METERS) return [];
    const roofFrontage = side && projectOnPath(candidate.coordinates, frontagePath);
    if (roofFrontage && side * roadSide(roofFrontage) < 0) {
      opposite = true;
      return [];
    }
    const approach = gateFrontage && projectOnPath(candidate.roadPoint ?? candidate.coordinates, frontagePath);
    // Prefer the frontage position, but use distance to distinguish a roof behind it.
    const offset = approach ? Math.abs(approach.along - gateFrontage.along) + distance / 4 : distance;
    return [{ outline, offset }];
  });
  if (!nearby.length && opposite) return null;
  return entranceMatch(uniqueEntranceOutline(nearby), frontagePath);
}

export function insideDifferentRoof(point, house, houses, footprints, candidates) {
  const measured = measuredOutlines(houses, footprints, candidates);
  const sources = new Set(roofSourcesFor(house));
  const separate = new Set(houses.filter(({ id }) => id !== house.id).flatMap(roofSourcesFor));
  return [...measured.values()].some((roof) => (!sources.has(roof.id) || separate.has(roof.id)) && containsPoint(point, roof)
    && (sources.size || !containsPoint(housePosition(house), roof)));
}

function sharesRoof(outline, sources) {
  const primary = primaryRoofForOutline(outline);
  if (primary && !sources.has(primary)) return false;
  return !outline.estimated || outline.sourceIds?.some((id) => sources.has(id));
}

function replacementEstimate(footprints, previous, knownSources = []) {
  if (!previous) return undefined;
  const sources = new Set(knownSources);
  const compatible = sources.size
    ? footprints.filter((outline) => !outline.sourceIds?.length || sharesRoof(outline, sources))
    : footprints;
  // Refits can renumber every cell. Use the old footprint center to find one replacement.
  return containingOutline(compatible, { id: previous.id, coordinates: previous.anchor, estimated: true });
}

function estimateOnRoofApproach(estimates, start, roof) {
  if (!roof) return undefined;
  const matches = estimates.filter((outline) => !outline.sourceIds?.length && segmentIntersectsArea(start, roof, outline));
  return matches.length === 1 ? matches[0] : undefined;
}

export function matchEditedOutlines(footprints, candidateIds, editedHouses, placement, ownedRoofIds = new Set()) {
  const outlines = footprints.filter(({ id }) => candidateIds.has(id));
  const estimates = outlines.filter(({ estimated }) => estimated);
  const mapped = new Map(outlines.filter(({ estimated }) => !estimated).map((outline) => [outline.id, outline]));
  const placedOutline = placement && outlines.find(({ id }) => id === placement.outlineId);
  const claims = new Map();
  const reservedRoofs = new Set();
  const locatedHouses = new Set();
  for (const house of editedHouses) {
    const sources = roofSourcesFor(house);
    const directlyPlaced = house.id === placement?.houseId;
    if (house.added && !sources.length && !directlyPlaced) {
      locatedHouses.add(house.id);
      continue;
    }
    const containing = containingOutline(outlines, house);
    const sourceRoofs = [...new Set(sources)].map((id) => mapped.get(id)).filter(Boolean);
    if (!directlyPlaced) {
      for (const roof of sourceRoofs) reservedRoofs.add(roof.id);
    }
    const savedRoofId = mappedOutlineFor(house);
    const knownRoof = mapped.get(savedRoofId);
    const previousRoof = knownRoof ?? (sourceRoofs.length === 1 ? sourceRoofs[0] : undefined);
    const sourceEstimates = sourceMatches(estimates, sources, savedRoofId);
    const sourceEstimate = sourceEstimates.length === 1 ? sourceEstimates[0]
      : replacementEstimate(sourceEstimates, house.estimate, sources);
    const directPlacement = directlyPlaced ? placedOutline ?? containing : undefined;
    const newMappedRoof = !sources.length && containing && !containing.estimated && !ownedRoofIds.has(containing.id)
      ? containing : undefined;
    const mayUsePosition = !sources.length || ((!house.manual || hasLocatedGate(house))
      && (sourceEstimates.includes(containing) || (!sourceEstimates.length && !containing?.sourceIds?.length)));
    const newEstimate = containing?.estimated && mayUsePosition ? containing : undefined;
    const knownOutline = directPlacement ?? newMappedRoof ?? previousRoof ?? sourceEstimate;
    const keepApproach = hasLocatedGate(house) || hasMeasuredApproach(house);
    const outline = knownOutline ?? (!sourceEstimates.length && keepApproach
      ? estimateOnRoofApproach(estimates, house.roofRoadPoint ?? housePosition(house), house.roofAnchor) : undefined)
      ?? (!sourceEstimates.length ? replacementEstimate(estimates, house.estimate, sources) : undefined) ?? newEstimate;
    if (outline || sources.length) locatedHouses.add(house.id);
    if (!outline) continue;
    // Preserve all records if one outline covers more than one edited household.
    claims.set(outline.id, claims.has(outline.id) ? null : house.id);
  }
  const claimed = new Map([...claims].flatMap(([outlineId, houseId]) => houseId === null ? [] : [[houseId, outlineId]]));
  return { claimed, occupiedOutlines: new Set([...claims.keys(), ...reservedRoofs]), locatedHouses };
}

function visibleRoof(outline, selection) {
  if (containsPoint(outline.anchor, selection) || containsPoint(selection.geometry.coordinates[0][0], outline)) return true;
  const polygons = outline.geometry.type === 'MultiPolygon' ? outline.geometry.coordinates : [outline.geometry.coordinates];
  return polygons.some(([ring]) => ring.some((point, index) =>
    index > 0 && segmentIntersectsArea(ring[index - 1], point, selection)));
}

export function houseFootprintLayer(footprints, houses, { claimed, occupiedOutlines }, selection, selectedId) {
  const byOutline = new Map(houses.filter(({ id }) => !claimed.has(id)).map((house) => [candidateOutlineId(house), house]));
  const footprintIds = new Set(footprints.map(({ id }) => id));
  const byMeasuredRoof = new Map();
  for (const house of houses) {
    const claimedOutline = claimed.get(house.id);
    if (claimedOutline) byOutline.set(claimedOutline, house);
    const roofId = mappedOutlineFor(house);
    if (roofId && !footprintIds.has(claimedOutline ?? candidateOutlineId(house))) {
      byMeasuredRoof.set(roofId, byMeasuredRoof.has(roofId) ? null : house);
    }
  }
  const feature = (outline, house, linked) => ({
    type: 'Feature', id: outline.id, geometry: outline.geometry,
    properties: { houseId: house?.id ?? outline.id, anchor: outline.anchor,
      linked, estimated: Boolean(outline.estimated), active: linked && selectedId === house.id },
  });
  const current = footprints.flatMap((outline) => {
    const sourceId = outline.sourceIds?.find((id) => byOutline.has(id));
    const house = byOutline.get(outline.id) ?? byOutline.get(sourceId)
      ?? (!outline.estimated ? byMeasuredRoof.get(outline.id) : undefined);
    const conflicting = outline.estimated && occupiedOutlines.has(outline.id) && claimed.get(house?.id) !== outline.id;
    const linked = Boolean(house && !conflicting && (claimed.get(house.id) === outline.id
      || (!house.manual && !hasLocatedGate(house)) || containsPoint(housePosition(house), outline)
      || (hasLocatedGate(house) && !outline.estimated && mappedOutlineFor(house) === outline.id)));
    if (outline.estimated && !linked) return [];
    if (!linked && (outline.verificationOnly || !containsPoint(outline.anchor, selection))) return [];
    return [feature(outline, house, linked)];
  });

  // A refit can cover several established households with a single estimated contour.
  const currentMapped = new Set(current.filter(({ properties }) => properties.linked && !properties.estimated)
    .map(({ properties }) => properties.houseId));
  const currentlyLinked = new Set(current.filter(({ properties }) => properties.linked).map(({ properties }) => properties.houseId));
  const saved = new Map();
  for (const house of houses) {
    const outline = house.mappedRoof ?? (hasLocatedGate(house) && !currentlyLinked.has(house.id) ? house.sourceRoof : undefined);
    if (!outline || outline.id !== mappedOutlineFor(house) || currentMapped.has(house.id) || !visibleRoof(outline, selection)) continue;
    saved.set(outline.id, saved.has(outline.id) ? null : feature(outline, house, true));
  }
  const recovered = [...saved.values()].filter(Boolean);
  const replacedHouses = new Set(recovered.map(({ properties }) => properties.houseId));
  const features = [...current.filter(({ id, properties }) => !saved.get(id) && !replacedHouses.has(properties.houseId)), ...recovered];
  return features.length ? { type: 'FeatureCollection', features } : null;
}

function sourceMatches(candidates, sourceIds, primaryRoofId) {
  const sources = new Set(sourceIds);
  const matched = candidates.filter((candidate) => sharesRoof(candidate, sources));
  if (!primaryRoofId || !matched.some(({ estimated, sourceIds }) => estimated && sourceIds?.includes(primaryRoofId))) return matched;
  return matched.filter(({ estimated, sourceIds }) => !estimated || sourceIds?.includes(primaryRoofId));
}

function nearestCandidate(candidates, points) {
  let nearest;
  let bestDistance = Infinity;
  for (const candidate of candidates) {
    const distance = Math.min(...points.map((point) => distanceBetween(point, candidate.coordinates)));
    if (distance <= SAME_DOOR_METERS && distance < bestDistance) {
      nearest = candidate;
      bestDistance = distance;
    }
  }
  return nearest;
}

function measuredRoofApproach(sourceRoof, roadPoint) {
  const { type, coordinates } = sourceRoof.geometry;
  const rings = type === 'MultiPolygon' ? coordinates.flat() : coordinates;
  let nearest;
  for (const ring of rings) {
    const point = projectOnPath(roadPoint, ring);
    if (point && (!nearest || point.distance < nearest.distance)) nearest = point;
  }
  return nearest ? { coordinates: nearest.coordinates, roadPoint } : null;
}

function setbackRoof(candidates, gate, estimate, frontagePath, outlinesById) {
  if (!estimate) return undefined;
  const entrance = projectOnPath(gate, frontagePath);
  const side = entrance && roadSide(entrance);
  if (!side) return undefined;
  const crossesEstimate = (approach) => {
    if (!approach?.roadPoint || distanceBetween(gate, approach.coordinates) > MAX_GATE_OFFSET_METERS) return false;
    const { coordinates, roadPoint } = approach;
    const roof = projectOnPath(coordinates, frontagePath);
    return roof && roadSide(roof) === side
      && Math.abs(roof.signedOffset) >= Math.abs(entrance.signedOffset)
      && segmentIntersectsArea(roadPoint, coordinates, estimate)
      && segmentIntersectsArea(gate, coordinates, estimate);
  };
  const measured = candidates.filter((candidate) => {
    if (!candidate.estimated) return crossesEstimate(candidate);
    const { sourceRoof, roofRoadPoint } = candidate;
    const roadPoint = roofRoadPoint ?? projectOnPath(sourceRoof.anchor, frontagePath)?.coordinates;
    return roadPoint && crossesEstimate(measuredRoofApproach(sourceRoof, roadPoint));
  });
  // A crop can clip the roof's center approach while the verified door is still inside.
  const matches = measured.length ? measured : candidates.filter((candidate) => {
    const roof = candidate.sourceRoof ?? outlinesById.get(candidate.id);
    return roof && crossesEstimate(measuredRoofApproach(roof, entrance.coordinates));
  });
  return matches.length === 1 ? matches[0] : undefined;
}

function preservedCandidates(previous, candidates) {
  const mapped = new Map();
  for (const house of previous) {
    const roofId = mappedOutlineFor(house);
    if (roofId) mapped.set(roofId, mapped.has(roofId) ? null : house);
  }
  const matches = new Map();
  const matchedHouses = new Set();
  const unmatchedCandidates = [];
  for (const candidate of candidates) {
    const roofId = primaryRoofForOutline(candidate);
    if (!mapped.has(roofId)) {
      unmatchedCandidates.push(candidate);
      continue;
    }
    const house = mapped.get(roofId);
    if (!house) continue;
    matches.set(candidate.id, house);
    matchedHouses.add(house.id);
  }

  const unmatchedHouses = previous.filter(({ id }) => !matchedHouses.has(id));
  const positionMatches = new Map();
  const matchCounts = new Map();
  for (const candidate of unmatchedCandidates) {
    const hasSource = primaryRoofForOutline(candidate) || candidate.sourceIds?.length;
    const samePosition = unmatchedHouses.filter((house) =>
      (!hasSource || (!mappedOutlineFor(house) && !house.sourceIds?.length))
      && distanceBetween(house.coordinates, candidate.coordinates) <= POSITION_ROUNDOFF_METERS);
    for (const { id } of samePosition) matchCounts.set(id, (matchCounts.get(id) ?? 0) + 1);
    if (samePosition.length === 1) positionMatches.set(candidate.id, samePosition[0]);
  }
  for (const [outlineId, house] of positionMatches) {
    if (matchCounts.get(house.id) === 1) matches.set(outlineId, house);
  }
  return matches;
}

export function reconcileCandidates(previous, candidates, footprints, selection, removed = [], manualSelection, placement,
  frontagePath, { previousSelection = selection, incomingFrontage = frontagePath } = {}) {
  const refreshed = new Map(candidates.map((candidate) => [candidate.id, candidate]));
  const outlinesById = new Map(footprints.map((outline) => [outline.id, outline]));
  const estimates = footprints.filter(({ id, estimated }) => estimated && refreshed.has(id));
  const edited = previous.filter(hasAddressEdits);
  const rejectedFrontage = incomingFrontage && !frontagePath;
  const observed = rejectedFrontage ? observedRoofIds(footprints, candidates) : measuredOutlines([], footprints, candidates);
  const unmeasuredEstimates = rejectedFrontage ? estimates.filter(({ sourceIds }) => !sourceIds?.length) : [];
  const corroborated = previous.filter((house) => {
    const roofId = mappedOutlineFor(house);
    if (rejectedFrontage && !roofId && !house.sourceIds?.length && containsPoint(housePosition(house), previousSelection)) {
      return Boolean(replacementEstimate(unmeasuredEstimates, house.estimate));
    }
    if (!hasMeasuredApproach(house) || !observed.has(roofId)) return false;
    const noReplacement = !refreshed.has(roofId) && !refreshed.has(candidateOutlineId(house));
    return noReplacement || (incomingFrontage && missesFrontage(house.roofRoadPoint, incomingFrontage));
  });
  const keptDoorIds = new Set([...edited, ...corroborated].map(({ id }) => id));
  const knownSources = new Set([...edited.flatMap(roofSourcesFor), ...removed.flatMap(({ sourceIds }) => sourceIds)]);
  const priorRoofs = new Set([...previous.map(mappedOutlineFor), ...removed.map(({ primaryRoofId }) => primaryRoofId)].filter(Boolean));
  const mergedRoofs = new Set();
  const consolidatedRoofs = new Set();
  for (const candidate of candidates) {
    if (!candidate.estimated || !primaryRoofForOutline(candidate)) continue;
    // A row fit can absorb a rear fragment unless another household has evidence for it.
    for (const source of candidate.sourceIds) {
      if (source === candidate.id) continue;
      const keptSeparately = edited.some((house) => mappedOutlineFor(house) !== candidate.id
        && roofSourcesFor(house).includes(source)) || removed.some(({ sourceIds }) => sourceIds.includes(source));
      const roofs = frontagePath && !keptSeparately ? consolidatedRoofs : mergedRoofs;
      roofs.add(source);
    }
  }
  for (const id of consolidatedRoofs) priorRoofs.delete(id);
  const preservedMerges = new Set(candidates.filter(({ id, estimated, sourceIds }) => estimated && priorRoofs.has(id)
    && sourceIds?.includes(id) && sourceIds.some((source) => source !== id && priorRoofs.has(source)))
    .map(({ id }) => id));
  const sourcesFor = (candidate) => primaryRoofForOutline(candidate)
    ? candidate.sourceIds?.filter((source) => source === candidate.id || !priorRoofs.has(source))
    : candidate.sourceIds;
  const inSelection = (house) => containsPoint(housePosition(house), selection);
  const retained = previous.filter((house) => {
    if (keptDoorIds.has(house.id)) return true;
    const roofId = mappedOutlineFor(house);
    return !consolidatedRoofs.has(roofId) && (preservedMerges.has(roofId)
      || (!refreshed.has(candidateOutlineId(house)) && (mergedRoofs.has(roofId) || !inSelection(house))));
  });
  const existingIds = new Set(retained.map(({ id }) => id));
  const matchingIds = new Set(refreshed.keys());
  const placedOutline = outlinesById.get(placement?.outlineId);
  if (placedOutline && !placedOutline.estimated) matchingIds.add(placedOutline.id);
  const keptDoors = retained.filter(({ id }) => keptDoorIds.has(id));
  const previousOwners = new Set(previous.filter((house) => containsPoint(housePosition(house), previousSelection))
    .map(mappedOutlineFor));
  const { claimed: matched, occupiedOutlines, locatedHouses } = matchEditedOutlines(
    footprints, matchingIds, keptDoors, placement, previousOwners,
  );
  for (const id of preservedMerges) occupiedOutlines.add(id);
  if (rejectedFrontage) {
    const keptSources = new Set(corroborated.flatMap(roofSourcesFor));
    for (const { id, sourceIds } of candidates) {
      if (sourceIds?.some((source) => keptSources.has(source))) occupiedOutlines.add(id);
    }
  }
  const newRoofs = candidates.filter((candidate) => {
    const { id, coordinates, estimated, sourceRoof } = candidate;
    return (!estimated || (sourceRoof && primaryRoofForOutline(candidate))) && outlinesById.has(id)
      && containsPoint(coordinates, selection) && !occupiedOutlines.has(id) && !knownSources.has(id) && !previousOwners.has(id);
  });
  const gateMatches = new Map();
  for (const house of edited) {
    const provisional = refreshed.get(matched.get(house.id));
    const verifiedGate = hasLocatedGate(house);
    const hasProvisionalApproach = house.estimate && !house.added;
    if (!newRoofs.length || house.id === placement?.houseId || (provisional && primaryRoofForOutline(provisional))
      || (!verifiedGate && !hasProvisionalApproach)
      || roofSourcesFor(house).length || !inSelection(house)) continue;
    const point = housePosition(house);
    const existingDoor = verifiedGate && isUnmappedManualGate(house) ? nearestCandidate(newRoofs, [point]) : undefined;
    const roof = existingDoor ?? (!house.added && frontagePath
      ? setbackRoof(newRoofs, point, house.estimate, frontagePath, outlinesById) : undefined);
    if (!roof) continue;
    gateMatches.set(roof.id, gateMatches.has(roof.id) ? null : house.id);
    locatedHouses.add(house.id);
  }
  // Only adopt a newly visible roof when a single edited doorway matches it.
  for (const [outlineId, houseId] of gateMatches) {
    occupiedOutlines.add(outlineId);
    if (houseId === null) continue;
    const provisional = matched.get(houseId);
    if (provisional) occupiedOutlines.delete(provisional);
    matched.set(houseId, outlineId);
  }
  const reconciled = retained.map((house) => {
    const outlineId = matched.get(house.id);
    if (!outlineId) return house;
    const candidate = refreshed.get(outlineId) ?? outlinesById.get(outlineId);
    const estimated = Boolean(candidate.estimated);
    const savedRoofId = mappedOutlineFor(house);
    const primaryRoofId = primaryRoofForOutline(candidate);
    const directlyPlaced = house.id === placement?.houseId;
    const point = housePosition(house);
    const formerEstimate = house.estimate;
    const replacesEstimate = directlyPlaced && !refreshed.has(outlineId) && !savedRoofId && formerEstimate
      && (containsPoint(point, formerEstimate)
        || (frontagePath && followsRoofApproach(point, projectOnPath(point, frontagePath), formerEstimate)));
    if (replacesEstimate) occupiedOutlines.add(formerEstimate.id);
    const savedSources = new Set(roofSourcesFor(house));
    const previousIds = new Set([candidateOutlineId(house), ...savedSources]);
    const savedFragment = primaryRoofId && house.sourceIds?.includes(primaryRoofId);
    const sameSource = savedRoofId && primaryRoofId ? savedRoofId === primaryRoofId || savedFragment
      : (candidate.sourceIds?.length ? candidate.sourceIds.some((id) => previousIds.has(id)) : previousIds.has(outlineId));
    const sameHome = !directlyPlaced || sameSource;
    const mappedOutlineId = sameHome ? savedRoofId ?? primaryRoofId : primaryRoofId;
    const primaryCandidate = refreshed.get(mappedOutlineId);
    const primaryOutline = outlinesById.get(mappedOutlineId);
    const mappedRoof = primaryOutline && !primaryOutline.estimated ? primaryOutline
      : sameHome && house.mappedRoof?.id === mappedOutlineId ? house.mappedRoof : undefined;
    const sourceRoof = mappedRoof ? undefined : primaryCandidate?.sourceRoof
      ?? (sameHome && house.sourceRoof?.id === mappedOutlineId ? house.sourceRoof : undefined);
    const roofAnchor = mappedRoofAnchor(primaryCandidate, primaryOutline)
      ?? (sameHome ? house.roofAnchor : undefined);
    const roofRoadPoint = (sameHome ? house.roofRoadPoint : undefined) ?? primaryCandidate?.roofRoadPoint;
    const freshSources = sourcesFor(candidate);
    // A refit is provisional. An established household keeps its roof evidence.
    const sourceIds = sameHome && savedSources.size
      ? house.sourceIds ?? freshSources?.filter((source) => savedSources.has(source))
      : freshSources;
    const previousEstimate = directlyPlaced ? undefined : house.estimate;
    const estimate = replacesEstimate ? formerEstimate : estimated ? previousEstimate ?? outlinesById.get(outlineId) : undefined;
    return outlineId !== candidateOutlineId(house) || estimated !== Boolean(house.estimated)
      || mappedOutlineId !== house.mappedOutlineId || roofAnchor !== house.roofAnchor || roofRoadPoint !== house.roofRoadPoint
      || sourceIds !== house.sourceIds || estimate !== house.estimate || mappedRoof !== house.mappedRoof || sourceRoof !== house.sourceRoof
      ? { ...house, outlineId, estimated, mappedOutlineId, ...(roofAnchor !== house.roofAnchor && { roofAnchor }),
        ...(roofRoadPoint !== house.roofRoadPoint && { roofRoadPoint }),
        ...(mappedRoof !== house.mappedRoof && { mappedRoof }),
        ...(sourceRoof !== house.sourceRoof && { sourceRoof }),
        ...(sourceIds !== house.sourceIds && { sourceIds }),
        ...(estimate !== house.estimate && { estimate }) } : house;
  });
  for (const id of reconciled.flatMap((house) => {
    if (inSelection(house)) {
      if (!house.estimated) return [candidateOutlineId(house)];
      if (matched.has(house.id) || roofSourcesFor(house).length) return [];
      // A contested estimate leaves the old association in place.
      return [replacementEstimate(estimates, house.estimate)?.id];
    }
    if (!hasAddressEdits(house)) return [];
    // A mapped outline keeps its identity when the door is temporarily outside the selection.
    return roofSourcesFor(house)
      .filter((id) => refreshed.has(id) && !refreshed.get(id).estimated);
  })) {
    if (id) occupiedOutlines.add(id);
  }
  for (const house of reconciled) {
    if (!hasAddressEdits(house) || !inSelection(house)) continue;
    const matches = sourceMatches(candidates, roofSourcesFor(house), mappedOutlineFor(house));
    if (matches.length) {
      for (const candidate of matches) occupiedOutlines.add(candidate.id);
    } else if (!locatedHouses.has(house.id) || (hasLocatedGate(house) && isUnmappedManualGate(house))) {
      const nearby = nearestCandidate(candidates, [housePosition(house)]);
      if (nearby) occupiedOutlines.add(nearby.id);
    }
  }
  for (const removal of removed) {
    const matches = sourceMatches(candidates, removal.sourceIds, removal.primaryRoofId);
    if (matches.length) {
      for (const candidate of matches) occupiedOutlines.add(candidate.id);
    } else {
      const sources = new Set(removal.sourceIds);
      const plausible = sources.size ? candidates.filter((candidate) => {
        const primary = primaryRoofForOutline(candidate);
        return !primary || sources.has(primary);
      }) : candidates;
      const replacement = estimateOnRoofApproach(estimates, removal.roofRoadPoint ?? removal.positions[0], removal.roofAnchor)
        ?? (frontagePath && newRoofs.length && removal.canMatchSetback && !sources.size
          ? setbackRoof(newRoofs, removal.positions[0], removal.estimate, frontagePath, outlinesById) : undefined)
        ?? replacementEstimate(estimates, removal.estimate, removal.sourceIds)
        ?? nearestCandidate(plausible, removal.positions);
      if (replacement) occupiedOutlines.add(replacement.id);
    }
  }
  const reservedDoors = [...reconciled.filter(inSelection).map(housePosition), ...removed.map(({ positions }) => positions[0])];
  const additions = candidates.filter(({ id, coordinates, estimated, sourceIds }) => !occupiedOutlines.has(id)
    && containsPoint(coordinates, selection) && !(manualSelection && containsPoint(coordinates, manualSelection))
    && (!estimated || sourceIds?.length || !reservedDoors.some((door) => distanceBetween(door, coordinates) <= POSITION_ROUNDOFF_METERS)));
  const replaced = previous.filter(({ id }) => !existingIds.has(id));
  const preserved = preservedCandidates(replaced, additions);
  for (const { id } of replaced) existingIds.add(id);
  return [...reconciled, ...additions.map((candidate) => {
    const { id: outlineId, estimated } = candidate;
    const prior = preserved.get(outlineId);
    const savedRoofId = prior && mappedOutlineFor(prior);
    const roofId = primaryRoofForOutline(candidate);
    const withoutSources = estimated && !candidate.sourceIds?.length;
    const preserveRoof = savedRoofId && (savedRoofId === roofId || withoutSources);
    // A fallback roof center does not supersede an established entrance.
    const coordinates = preserveRoof && !candidate.roadPoint && hasMeasuredApproach(prior)
      ? prior.coordinates : candidate.coordinates;
    const sourceIds = withoutSources && preserveRoof ? prior.sourceIds : sourcesFor(candidate);
    // The service can reuse an estimate's outline ID at a different position.
    let id = prior?.id;
    if (!id) {
      id = outlineId;
      for (let suffix = 1; existingIds.has(id); suffix += 1) id = `estimate:${suffix}:${outlineId}`;
    }
    existingIds.add(id);
    const outline = outlinesById.get(outlineId);
    const estimate = estimated ? outline : undefined;
    const mappedRoof = !estimated ? outline : preserveRoof && !candidate.sourceRoof ? prior.mappedRoof : undefined;
    const sourceRoof = mappedRoof ? undefined : candidate.sourceRoof ?? (preserveRoof ? prior.sourceRoof : undefined);
    const roofAnchor = mappedRoofAnchor(candidate, outline) ?? (preserveRoof ? prior.roofAnchor : undefined);
    const roofRoadPoint = candidate.roofRoadPoint ?? (preserveRoof ? prior.roofRoadPoint : undefined);
    return { id, coordinates, estimated: Boolean(estimated), ...(id !== outlineId && { outlineId }),
      ...(withoutSources && preserveRoof && { mappedOutlineId: savedRoofId }),
      ...(sourceIds && { sourceIds }), ...(estimate && { estimate }), ...(mappedRoof && { mappedRoof }), ...(sourceRoof && { sourceRoof }),
      ...(roofAnchor && { roofAnchor }), ...(roofRoadPoint && { roofRoadPoint }) };
  })];
}
