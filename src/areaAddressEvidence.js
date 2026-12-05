import { containsPoint, firstSegmentContact } from './area.js';
import { HOUSE_NUMBER } from './addressApi.js';
import { streetName } from './addressStreetSearch.js';
import { distanceBetween, projectOnPath } from './lineGeometry.js';
import { publicImageryMessage } from './publicImagery.js';
import { pauseReason } from './addressInvestigation.js';

export function matchAreaEntrances(entrances, features, path, houses) {
  const separateRoofs = features.filter(({ properties }) => !properties.estimated);
  const occupied = new Map(houses.filter(({ number }) => number).map(({ number, id }) => [number, id]));
  const matches = new Map();
  const conflicts = new Set();
  for (const entry of entrances) {
    const { point } = entry;
    const inside = separateRoofs.filter((roof) => containsPoint(point, roof));
    let roof = inside.length === 1 ? inside[0] : undefined;
    if (!inside.length && path) {
      const approached = projectOnPath(point, path);
      if (approached && approached.distance >= 2 && approached.distance <= 25) {
        const end = point.map((value, i) => value + (value - approached.coordinates[i]) * 18 / approached.distance);
        const length = distanceBetween(point, end);
        const hits = separateRoofs.map((item) => ({ item, along: firstSegmentContact(point, end, item) * length }))
          .filter(({ along }) => Number.isFinite(along)).sort((a, b) => a.along - b.along);
        if (hits[0] && (!hits[1] || hits[1].along - hits[0].along > 1)) roof = hits[0].item;
      }
    }
    if (!roof?.properties.linked) continue;
    const id = roof.properties.houseId;
    const house = houses.find((item) => item.id === id);
    if (!house || (house.number && house.number !== entry.number)
      || (occupied.has(entry.number) && occupied.get(entry.number) !== id)) continue;
    if (matches.has(id)) conflicts.add(id);
    matches.set(id, entry);
  }
  for (const id of conflicts) matches.delete(id);
  return matches;
}

export function verifiedEntrancesInSelection(records, selection) {
  return records.flatMap(({ id, street, surveyStreet, houseNumber, entrance, approachStreet, footprint, viewpoint, surveyProof }) => {
    const point = [entrance?.lng, entrance?.lat];
    if (!point.every(Number.isFinite) || !containsPoint(point, selection)) return [];
    return [{ addressId: id, street, ...(surveyStreet ? { surveyStreet } : {}), number: houseNumber, source: 'verified', point, approachStreet, footprint, viewpoint,
      ...(surveyProof?.jobId ? { surveyJob: surveyProof.jobId } : {}) }];
  });
}

export function currentAreaEntrances(entrances, acceptedEntrances, street, selection, { canonicalStreet, registryIsCurrent } = {}) {
  const names = new Set([street, canonicalStreet].filter(Boolean).map(streetName));
  const key = names.size ? (entry) => entry.number : (entry) => entry.addressId;
  const updates = new Map(acceptedEntrances.filter((entry) => !names.size || names.has(streetName(entry.street))
    || (entry.surveyStreet && names.has(streetName(entry.surveyStreet))))
    .map((entry) => [key(entry), entry]));
  const prior = registryIsCurrent ? entrances.filter((entry) => entry.source !== 'verified') : entrances;
  if (!updates.size) return prior;
  // An investigation can finish with an older snapshot of a door just saved here.
  return [...prior.filter((entry) => !updates.has(key(entry))),
    ...[...updates.values()].filter(({ point }) => containsPoint(point, selection))];
}

export function savedAreaDoorViews(entrances, selection, street) {
  return entrances.flatMap(({ source, number, point, facade, approachStreet, footprint, viewpoint, addressId, surveyJob, street: postalStreet }) => {
    if (source !== 'verified' || typeof number !== 'string' || !HOUSE_NUMBER.test(number)
      || !Array.isArray(point) || point.length !== 2 || !point.every(Number.isFinite)
      || !containsPoint(point, selection)) return [];
    const [lng, lat] = point;
    return [{ houseNumber: number, point: { lng, lat }, verified: true, facade, footprint, addressId,
      ...(surveyJob ? { surveyJob } : {}),
      street: postalStreet ?? street, approachStreet: approachStreet ?? postalStreet ?? street, viewpoint: viewpoint ?? facade?.viewpoint }];
  });
}

export function surveyDoorViews(report, selection, householdReport) {
  const hasCurrentStreet = report?.street && householdReport && (householdReport.street === report.street
    || householdReport.streets?.includes(report.street));
  const unlocated = new Set((householdReport?.unlocatedReadings ?? report?.unlocatedReadings ?? [])
    .filter((reading) => (reading.street ?? householdReport?.street ?? report?.street) === report?.street)
    .map((reading) => reading.number));
  return (report?.doors ?? []).flatMap((row) => {
    const { status, number, point, neighbors, displayPoint, literal, rawLiteral, viewpoint } = row;
    if (status === 'inferred' && !hasCurrentStreet && point && neighbors?.length === 2 && containsPoint([point.lng, point.lat], selection)) {
      return [{ houseNumber: number, inferredPoint: point, point, inferredRange: neighbors, approachStreet: report.street }];
    }
    if (['read', 'paired'].includes(status) && !unlocated.has(number) && displayPoint && containsPoint([displayPoint.lng, displayPoint.lat], selection)) {
      return [{ houseNumber: number, displayPoint, observedLiteral: literal, viewpoint, verified: false,
        cameras: row.cameras,
        ...(rawLiteral ? { rawLiteral } : {}),
        surveyJob: report.jobId, approachStreet: report.street }];
    }
    return [];
  });
}

export function householdNumberEvidence(house, slot, entrance) {
  const confirmed = new Set([
    house.streetEntrance && house.number, entrance?.number, slot?.status === 'verified' && slot.number,
  ].filter(Boolean));
  if (slot?.status === 'conflict' || confirmed.size > 1) return { state: 'review' };
  if (confirmed.size) return { state: 'confirmed', number: [...confirmed][0] };
  if (slot?.status === 'inferred') return { state: 'inferred', number: slot.number };
  return null;
}

export function areaDoorRows(houseRows, views, distinguishAddresses = false) {
  const located = new Set(houseRows.filter(({ number, state }) => number && state === 'confirmed').map(({ number }) => number));
  const hideUnplaced = views.some(({ houseNumber, displayPoint }) => !displayPoint && !located.has(houseNumber));
  const key = (view) => distinguishAddresses ? view.addressId ?? view.houseNumber : view.houseNumber;
  const saved = new Map(views.filter(({ verified, footprint }) => verified && footprint).map((view) => [key(view), view]));
  const streetNumbers = new Set();
  const viewNumbers = new Set();
  const included = new Set();
  const covered = new Set();
  const rows = [];
  for (const evidence of views) {
    const number = evidence.houseNumber;
    const identity = key(evidence);
    const view = saved.get(identity) ?? evidence;
    if (included.has(identity) || (!distinguishAddresses && located.has(number) && !saved.has(identity))) continue;
    included.add(identity);
    viewNumbers.add(number);
    if (view.verified) {
      located.delete(number);
      located.add(identity);
    } else streetNumbers.add(number);
    rows.push({ number, view });
  }
  if (!rows.length) return { rows: houseRows, candidates: [], streetNumbers, viewNumbers, located, covered };

  const candidates = [];
  const savedRoofs = [...saved.values()].map(({ footprint }) => ({ geometry: footprint }));
  for (const row of houseRows) {
    const anchor = row.house.roofAnchor ?? row.house.coordinates;
    const duplicateRoof = row.state !== 'confirmed' && anchor && savedRoofs.some((roof) => containsPoint(anchor, roof));
    if (duplicateRoof || (!distinguishAddresses && row.state === 'confirmed' && saved.has(row.number))) covered.add(row.house.id);
    if (viewNumbers.has(row.number) || duplicateRoof || (hideUnplaced && !row.number)) candidates.push(row);
    else rows.push(row);
  }
  rows.sort((a, b) => Number(!a.number) - Number(!b.number)
    || (a.number ?? '').localeCompare(b.number ?? '', undefined, { numeric: true }));
  return { rows, candidates, streetNumbers, viewNumbers, located, covered };
}

export function displayedAreaFootprints(layer, candidates, savedRoofs = new Map(), { showCandidates = false, covered = new Set() } = {}) {
  const unmatched = new Set(candidates.map(({ house }) => house.id));
  const savedAreas = [...savedRoofs.values()].map(({ footprint }) => ({ geometry: footprint }));
  const extra = [];
  const byHouse = new Map();
  for (const feature of layer?.features ?? []) {
    const { houseId, linked, estimated, anchor } = feature.properties;
    if (covered.has(houseId)) continue;
    if (showCandidates) {
      if (linked || !anchor || !savedAreas.some((roof) => containsPoint(anchor, roof))) extra.push(feature);
      continue;
    }
    if (!linked || unmatched.has(houseId)) continue;
    const previous = byHouse.get(houseId);
    if (!previous || (previous.properties.estimated && !estimated)) byHouse.set(houseId, feature);
  }
  for (const [houseId, { footprint }] of savedRoofs) {
    byHouse.set(houseId, { type: 'Feature', geometry: footprint, properties: { houseId, linked: true } });
  }
  const features = [...extra, ...byHouse.values()];
  return features.length ? { type: 'FeatureCollection', features } : null;
}

export function areaEvidenceMessage(result) {
  if (!result) return '正在核查选区内的门口记录与影像…';
  if (result.status === 'paused') return pauseReason(result.reason);
  if (result.status === 'stored_selection') return '已载入选区内的数据库记录，可继续核对具体户位。';
  if (result.sourceEngine === 'google_survey') {
    const { read = 0, formatSuggested = 0 } = result.report?.counts ?? {};
    const suggested = formatSuggested ? ` · 按格式推测 ${formatSuggested} 个号码` : '';
    return `上次取景查了 ${result.scanned} 个视角，读到 ${read} 种号码${suggested}。已核对 ${result.entrances.length} 个入口。`;
  }
  if (result.error || result.status === 'failed' || result.status === 'busy') return '门口证据暂时无法读取。';
  if (result.status === 'outside_survey') return '这条街还没有进入本地门口资料库。';
  if (result.status === 'scan_busy') return '影像核查正在处理。';
  if (result.status === 'scan_incomplete') return `已检查 ${result.scanned} 张，影像尚未查完。`;
  if (result.streetWalk?.views.length) return result.entrances.length
    ? `已复用 ${result.entrances.length} 处门口。其他门口仍待核对。`
    : '已沿街查看，选区内的门口仍待核对。';
  if (result.status === 'no_coverage') return result.entrances.length
    ? `已复用 ${result.entrances.length} 户记录，其余户位缺沿街原图。`
    : publicImageryMessage(result.publicImagery) || '选区附近没有可自动读号的沿街照片。';
  if (result.status === 'ambiguous') return '照片读数指向多个门口，仍待核对。';
  if (result.plate) return '已找到门牌照片，门口位置待核对。';
  return result.entrances.length ? `已核对 ${result.entrances.length} 处门口。`
    : `已检查 ${result.scanned} 张影像，门口仍待核对。`;
}
